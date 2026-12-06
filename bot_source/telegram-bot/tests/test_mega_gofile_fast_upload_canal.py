"""Tests integrados para Mega/GoFile (HostLinkError + carpetas), subida MTProto paralela y canal destino predeterminado."""

from __future__ import annotations

import asyncio
import importlib
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_stubs() -> None:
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
            asql.Row = sqlite3.Row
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
    if not hasattr(h, "Client"):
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

    h_filters = sys.modules.get("hydrogram.filters")
    if h_filters is None:
        h_filters = types.ModuleType("hydrogram.filters")
        sys.modules["hydrogram.filters"] = h_filters
    for attr in ("text", "private", "video", "document", "animation", "photo", "reply", "audio"):
        if not hasattr(h_filters, attr):
            setattr(h_filters, attr, _FakeFilter(kind=attr))
    if not hasattr(h_filters, "command"):
        h_filters.command = lambda cmd, *_a, **_kw: _FakeFilter(commands=cmd, kind="command")
    if not hasattr(h_filters, "regex"):
        h_filters.regex = lambda pattern, *_a, **_kw: _FakeFilter(pattern=pattern, kind="regex")
    if not hasattr(h, "filters"):
        h.filters = h_filters

    h_enums = sys.modules.get("hydrogram.enums")
    if h_enums is None:
        h_enums = types.ModuleType("hydrogram.enums")
        sys.modules["hydrogram.enums"] = h_enums
    if not hasattr(h_enums, "ParseMode"):
        h_enums.ParseMode = types.SimpleNamespace(MARKDOWN="markdown", HTML="html", DISABLED="disabled")
    if not hasattr(h_enums, "ChatType"):
        h_enums.ChatType = types.SimpleNamespace(
            PRIVATE="private", BOT="bot", GROUP="group", SUPERGROUP="supergroup", CHANNEL="channel"
        )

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
    for t_name in ("Message", "CallbackQuery"):
        if not hasattr(h_types, t_name):
            setattr(h_types, t_name, object)

    h_fid = sys.modules.get("hydrogram.file_id")
    if h_fid is None:
        h_fid = types.ModuleType("hydrogram.file_id")
        h_fid.FileId = object
        h_fid.FileType = object
        sys.modules["hydrogram.file_id"] = h_fid

    h_raw = sys.modules.get("hydrogram.raw")
    if h_raw is None:
        h_raw = types.ModuleType("hydrogram.raw")
        h_raw.__path__ = []
        sys.modules["hydrogram.raw"] = h_raw

    h_raw_fn = sys.modules.get("hydrogram.raw.functions")
    if h_raw_fn is None:
        h_raw_fn = types.ModuleType("hydrogram.raw.functions")
        h_raw_fn.__path__ = []
        sys.modules["hydrogram.raw.functions"] = h_raw_fn

    h_raw_up = sys.modules.get("hydrogram.raw.functions.upload")
    if h_raw_up is None:
        h_raw_up = types.ModuleType("hydrogram.raw.functions.upload")
        sys.modules["hydrogram.raw.functions.upload"] = h_raw_up
    for cls_name in ("GetFile", "SaveBigFilePart", "SaveFilePart"):
        if not hasattr(h_raw_up, cls_name):
            setattr(
                h_raw_up,
                cls_name,
                type(cls_name, (), {"__init__": lambda self, **kw: self.__dict__.update(kw)}),
            )

    h_raw_msg = sys.modules.get("hydrogram.raw.functions.messages")
    if h_raw_msg is None:
        h_raw_msg = types.ModuleType("hydrogram.raw.functions.messages")
        sys.modules["hydrogram.raw.functions.messages"] = h_raw_msg
    if not hasattr(h_raw_msg, "SendMedia"):
        h_raw_msg.SendMedia = type("SendMedia", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})

    h_raw_ty = sys.modules.get("hydrogram.raw.types")
    if h_raw_ty is None:
        h_raw_ty = types.ModuleType("hydrogram.raw.types")
        sys.modules["hydrogram.raw.types"] = h_raw_ty

    class _StubRawType:
        def __init__(self, **kw) -> None:
            self.__dict__.update(kw)

    for raw_cls in (
        "InputDocumentFileLocation",
        "InputFileBig",
        "InputFile",
        "DocumentAttributeFilename",
        "DocumentAttributeVideo",
        "InputMediaUploadedDocument",
    ):
        if not hasattr(h_raw_ty, raw_cls):
            setattr(h_raw_ty, raw_cls, type(raw_cls, (_StubRawType,), {}))

    if "hydrogram.session" not in sys.modules:
        h_sess = types.ModuleType("hydrogram.session")
        h_sess.Session = object
        sys.modules["hydrogram.session"] = h_sess


_ensure_stubs()

import config  # noqa: E402
from core import database, error_classify, fast_transfer, host_extractors, queue_manager, ui_helpers  # noqa: E402
from handlers import user_handlers  # noqa: E402


class _FakeAsyncCursor:
    def __init__(self, cur: sqlite3.Cursor) -> None:
        self._cur = cur

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a) -> None:
        self._cur.close()

    async def fetchone(self):
        return self._cur.fetchone()

    async def fetchall(self):
        return self._cur.fetchall()


class _FakeAsyncSQLiteConn:
    def __init__(self) -> None:
        self._conn = sqlite3.connect(":memory:")
        self._conn.row_factory = sqlite3.Row

    async def executescript(self, sql: str) -> None:
        self._conn.executescript(sql)

    def execute(self, sql: str, params=()):
        cur = self._conn.execute(sql, params)
        return _FakeAsyncCursor(cur)

    async def execute_async(self, sql: str, params=()):
        return self._conn.execute(sql, params)

    async def commit(self) -> None:
        self._conn.commit()

    async def close(self) -> None:
        self._conn.close()


class _AwaitableExecuteConn:
    """Permite usar tanto `await conn.execute(...)` como `async with conn.execute(...)` igual que aiosqlite."""

    def __init__(self) -> None:
        self._raw = sqlite3.connect(":memory:")
        self._raw.row_factory = sqlite3.Row

    async def executescript(self, sql: str) -> None:
        self._raw.executescript(sql)

    def execute(self, sql: str, params=()):
        raw = self._raw

        class _ExecCtx:
            def __init__(self) -> None:
                self._cur = raw.execute(sql, params)

            def __await__(self):
                async def _ret():
                    return self

                return _ret().__await__()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a) -> None:
                self._cur.close()

            async def fetchone(self):
                return self._cur.fetchone()

            async def fetchall(self):
                return self._cur.fetchall()

        return _ExecCtx()

    async def commit(self) -> None:
        self._raw.commit()

    async def close(self) -> None:
        self._raw.close()


class _FakeMsg:
    def __init__(self, uid: int = 1001, chat_id: int = 1001, text: str = "") -> None:
        self.from_user = types.SimpleNamespace(id=uid, first_name="Tester", username="tester")
        self.chat = types.SimpleNamespace(id=chat_id, type="private")
        self.text = text
        self.caption = ""
        self.edits: list[tuple[str, object]] = []
        self.replies: list["_FakeMsg"] = []
        self.reply_markup = None
        self.deleted = False

    async def reply_text(self, text: str, reply_markup=None, **_kw):
        child = _FakeMsg(uid=self.from_user.id, chat_id=self.chat.id, text=text)
        child.reply_markup = reply_markup
        self.replies.append(child)
        return child

    async def edit_text(self, text: str, reply_markup=None, **_kw):
        self.text = text
        self.reply_markup = reply_markup
        self.edits.append((text, reply_markup))
        return self

    async def edit_reply_markup(self, reply_markup=None, **_kw):
        self.reply_markup = reply_markup
        self.edits.append((self.text, reply_markup))
        return self

    async def delete(self):
        self.deleted = True


class _FakeQuery:
    def __init__(self, uid: int, msg: _FakeMsg, data: str) -> None:
        self.from_user = types.SimpleNamespace(id=uid, first_name="Tester", username="tester")
        self.message = msg
        self.data = data
        self.answers: list[tuple[str, bool]] = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.answers.append((text, show_alert))


class _FakeApp:
    def __init__(self) -> None:
        self.msg_handlers: list[tuple[object, object]] = []
        self.cb_handlers: list[tuple[str, object]] = []
        self.sent_docs: list[dict] = []
        self.sent_videos: list[dict] = []
        self.sent_texts: list[tuple[int, str]] = []

    def on_message(self, filt, group: int = 0):
        def _dec(fn):
            self.msg_handlers.append((filt, fn))
            return fn

        return _dec

    def on_callback_query(self, filt):
        def _dec(fn):
            self.cb_handlers.append((getattr(filt, "pattern", ""), fn))
            return fn

        return _dec

    def get_cmd(self, name: str):
        for filt, fn in self.msg_handlers:
            if name in getattr(filt, "commands", ()):
                return fn
        raise KeyError(name)

    def get_cb(self, pattern: str):
        for pat, fn in self.cb_handlers:
            if pat == pattern:
                return fn
        raise KeyError(pattern)

    async def send_message(self, chat_id: int, text: str, **_kw):
        self.sent_texts.append((chat_id, text))
        return _FakeMsg(chat_id=chat_id, text=text)

    async def send_document(self, chat_id: int, document: str, **kw):
        self.sent_docs.append({"chat_id": chat_id, "document": document, **kw})
        return _FakeMsg(chat_id=chat_id)

    async def send_video(self, chat_id: int, video: str, **kw):
        self.sent_videos.append({"chat_id": chat_id, "video": video, **kw})
        return _FakeMsg(chat_id=chat_id)

    async def get_chat(self, cid: int):
        return types.SimpleNamespace(id=cid, title=f"Grupo {cid}")


class TestMegaGofileFastUploadAndCanal(unittest.TestCase):
    def test_host_link_error_classification_and_keep_resumable_cleanup(self) -> None:
        perm_err = error_classify.HostLinkError("Este archivo de MEGA no existe o fue eliminado.")
        cat_perm, transient_perm = error_classify.classify_download_error(perm_err)
        self.assertFalse(transient_perm)
        self.assertEqual(cat_perm, "not_found")

        busy_err = error_classify.HostLinkError("GoFile está saturado o exige cuenta premium temporalmente.")
        cat_busy, transient_busy = error_classify.classify_download_error(busy_err)
        self.assertTrue(transient_busy)
        self.assertEqual(cat_busy, "other")

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            resumable_mp4 = jdir / "movie.mp4"
            mega_tmp = jdir / "abc123.megatmp"
            ytdlp_part = jdir / "movie.mp4.part"
            empty_file = jdir / "empty.bin"
            resumable_mp4.write_bytes(b"12345")
            mega_tmp.write_bytes(b"67890")
            ytdlp_part.write_bytes(b"partial")
            empty_file.write_bytes(b"")

            queue_manager._clear_job_dir_partials(jdir, keep_resumable=True)
            self.assertTrue(resumable_mp4.exists())
            self.assertTrue(mega_tmp.exists())
            self.assertFalse(ytdlp_part.exists())
            self.assertFalse(empty_file.exists())

            queue_manager._clear_job_dir_partials(jdir, keep_resumable=False)
            self.assertFalse(resumable_mp4.exists())
            self.assertFalse(mega_tmp.exists())

    def test_mega_gofile_folder_keyboard_and_cb_host_folder_flow(self) -> None:
        folder = host_extractors.HostFolder(
            host="mega",
            title="Pack Android + Video",
            items=[
                host_extractors.HostFolderItem(
                    name="rom_redmi9.zip",
                    url="https://mega.nz/folder/ABC#KEY/file/111",
                    size=500 * 1024 * 1024,
                    rel_path="rom_redmi9.zip",
                ),
                host_extractors.HostFolderItem(
                    name="tutorial_instalacion.mkv",
                    url="https://mega.nz/folder/ABC#KEY/file/222",
                    size=120 * 1024 * 1024,
                    rel_path="tutorial_instalacion.mkv",
                ),
                host_extractors.HostFolderItem(
                    name="checksums.txt",
                    url="https://mega.nz/folder/ABC#KEY/file/333",
                    size=1024,
                    rel_path="checksums.txt",
                ),
            ],
            skipped=1,
        )

        enqueued_jobs: list[queue_manager.CompressionJob] = []
        registered_batches: list[dict] = []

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

            async def get_effective_output_channel(self, _uid: int, default_channel_id: int = 0):
                return (default_channel_id, f"Grupo {default_channel_id}") if default_channel_id else (None, "")

        class _FakeQueue:
            def register_batch(self, batch_id: str, **kw) -> None:
                registered_batches.append({"batch_id": batch_id, **kw})

            async def enqueue(self, job: queue_manager.CompressionJob) -> int:
                enqueued_jobs.append(job)
                return len(enqueued_jobs)

        with tempfile.TemporaryDirectory() as td:
            cfg = types.SimpleNamespace(
                owner_id=1001,
                work_dir=Path(td),
                bin_dir=Path(td),
                workspace_dir=Path(td),
                data_dir=Path(td),
                max_extract_gb=10.0,
                default_output_channel_id=-1005877575309,
                gofile_token="",
            )
            app = _FakeApp()
            user_handlers.register_user_handlers(
                app,
                cfg,
                _FakeDB(),
                _FakeQueue(),
                types.SimpleNamespace(is_connected=False),
            )

            cmd_leech = app.get_cmd("leech")
            cb_fld = app.get_cb("^fld:")

            msg = _FakeMsg(uid=1001, chat_id=1001, text="/leech https://mega.nz/folder/ABC#KEY")
            with mock.patch.object(user_handlers, "expand_host_folder", new=mock.AsyncMock(return_value=folder)):
                asyncio.run(cmd_leech(app, msg))

            panel = msg.replies[-1]
            self.assertIn("Carpeta MEGA Detectada", panel.text)
            flat_cbs = [btn.callback_data for row in panel.reply_markup.inline_keyboard for btn in row]
            tog0 = next(c for c in flat_cbs if c.startswith("fld:tog:") and ":0:" in c)
            job_id = tog0.split(":")[2]

            # Marcar archivo 0 (.zip) y archivo 1 (.mkv), cambiar a Comprimir, activar partes y lote ordenado
            asyncio.run(cb_fld(app, _FakeQuery(1001, panel, f"fld:tog:{job_id}:0:0")))
            asyncio.run(cb_fld(app, _FakeQuery(1001, panel, f"fld:tog:{job_id}:1:0")))
            asyncio.run(cb_fld(app, _FakeQuery(1001, panel, f"fld:act:{job_id}")))
            asyncio.run(cb_fld(app, _FakeQuery(1001, panel, f"fld:parts:{job_id}")))
            asyncio.run(cb_fld(app, _FakeQuery(1001, panel, f"fld:batch:{job_id}")))
            asyncio.run(cb_fld(app, _FakeQuery(1001, panel, f"fld:selgo:{job_id}")))

            self.assertEqual(len(enqueued_jobs), 2)
            self.assertEqual(len(registered_batches), 1)
            zip_job, mkv_job = enqueued_jobs
            self.assertEqual(zip_job.filename, "rom_redmi9.zip")
            self.assertEqual(zip_job.action_kind, "leech")
            self.assertTrue(zip_job.options.send_as_document)
            self.assertTrue(zip_job.preserve_filename)

            self.assertEqual(mkv_job.filename, "tutorial_instalacion.mkv")
            self.assertEqual(mkv_job.action_kind, "compress")
            self.assertNotEqual(mkv_job.options.split_parts_mb, 0)
            self.assertTrue(mkv_job.preserve_filename)
            self.assertEqual(mkv_job.batch_id, registered_batches[0]["batch_id"])

    def test_fast_transfer_send_media_fast_for_bot_and_premium_plus_fallback(self) -> None:
        # Asegura que send_media_fast está cableado en QueueManager y funciona con FastTransferPool
        invoked_raw: list[tuple[int, object]] = []

        class _FakeParser:
            async def parse(self, text: str, _pm):
                return {"message": text, "entities": []}

        class _FastRawClient:
            def __init__(self, tag: int) -> None:
                self.tag = tag
                self.parser = _FakeParser()
                self.session = types.SimpleNamespace(dc_id=2)

            async def resolve_peer(self, chat_id: int):
                return types.SimpleNamespace(peer_id=chat_id)

            async def invoke(self, req, sleep_threshold: int = 30):
                invoked_raw.append((self.tag, req))
                return types.SimpleNamespace(ok=True)

        bot_cli = _FastRawClient(1)
        prem_cli = _FastRawClient(2)

        with tempfile.TemporaryDirectory() as td:
            media_file = Path(td) / "demo_fast.mp4"
            media_file.write_bytes(b"\x00" * (5 * 1024 * 1024))
            thumb_file = Path(td) / "thumb.jpg"
            thumb_file.write_bytes(b"JPG")

            pool = fast_transfer.FastTransferPool(bot_cli, workers=10)
            self.assertEqual(pool.workers, 10)

            class _StubRawObj:
                def __init__(self, **kw) -> None:
                    self.__dict__.update(kw)

            _SendMediaCls = type("SendMedia", (_StubRawObj,), {})
            with (
                mock.patch.object(fast_transfer, "_HAS_RAW_SEND_MEDIA", True),
                mock.patch.object(fast_transfer, "SendMedia", _SendMediaCls),
                mock.patch.object(fast_transfer, "DocumentAttributeFilename", type("DocumentAttributeFilename", (_StubRawObj,), {})),
                mock.patch.object(fast_transfer, "DocumentAttributeVideo", type("DocumentAttributeVideo", (_StubRawObj,), {})),
                mock.patch.object(fast_transfer, "InputMediaUploadedDocument", type("InputMediaUploadedDocument", (_StubRawObj,), {})),
            ):
                res = asyncio.run(
                    pool.send_media_fast(
                        send_client=prem_cli,
                        chat_id=-1005877575309,
                        file_path=media_file,
                        caption="Entrega rápida",
                        parse_mode=fast_transfer.ParseMode.MARKDOWN,
                        as_document=False,
                        duration_sec=90,
                        width=1280,
                        height=720,
                        thumb_path=thumb_file,
                    )
                )
            self.assertTrue(getattr(res, "ok", False))
            # Todas las invocaciones (partes del archivo + thumb + SendMedia) usaron prem_cli (tag=2)
            self.assertTrue(all(tag == 2 for tag, _ in invoked_raw))
            send_media_calls = [req for _, req in invoked_raw if type(req).__name__ == "SendMedia"]
            self.assertEqual(len(send_media_calls), 1)
            self.assertEqual(send_media_calls[0].peer.peer_id, -1005877575309)

        # Verificar fallback limpio en QueueManager._deliver_raw_stream_parts si send_media_fast falla
        with tempfile.TemporaryDirectory() as td:
            part = Path(td) / "big_part.mp4"
            part.write_bytes(b"A" * (4 * 1024 * 1024 + 1024))
            bot_app = _FakeApp()
            prem_fallback_videos: list[dict] = []

            class _PremClient:
                async def send_video(self, chat_id: int, video: str, **kw):
                    prem_fallback_videos.append({"chat_id": chat_id, "video": video, **kw})

            class _DBStub:
                async def get_effective_output_channel(self, _uid: int, default_channel_id: int = 0):
                    return (default_channel_id, f"Grupo {default_channel_id}") if default_channel_id else (None, "")

                async def get_setting(self, _k: str, default: str = ""):
                    return default

            cfg = config.BotConfig(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                owner_id=1001,
                work_dir=Path(td),
                bin_dir=Path(td),
                data_dir=Path(td),
                workspace_dir=Path(td),
            )
            self.assertEqual(cfg.default_output_channel_id, -1005877575309)
            self.assertEqual(cfg.fast_transfer_workers, 10)

            qm = queue_manager.QueueManager(
                client=bot_app,
                config=cfg,
                db=_DBStub(),
                direct_store=types.SimpleNamespace(enabled=False),
                user_session=types.SimpleNamespace(is_connected=True, is_premium=True, client=_PremClient()),
            )
            qm.fast_pool = types.SimpleNamespace(
                send_media_fast=mock.AsyncMock(side_effect=RuntimeError("raw fallback simulado"))
            )
            job = queue_manager.CompressionJob(
                job_id="jfast",
                user_id=1001,
                user_label="Tester",
                chat_id=1001,
                status_message=None,
                filename="big_part.mp4",
                options=queue_manager.CompressionOptions(),
            )
            updater = mock.AsyncMock()
            with mock.patch.object(queue_manager, "TELEGRAM_MAX_UPLOAD_BYTES", 1024 * 1024):
                via_link = asyncio.run(
                    qm._deliver_raw_stream_parts(
                        job=job,
                        files_to_send=[part],
                        caption="Prueba fallback",
                        thumb_path=None,
                        duration_sec=10,
                        width=640,
                        height=360,
                        updater=updater,
                    )
                )
            self.assertFalse(via_link)
            qm.fast_pool.send_media_fast.assert_awaited()
            self.assertEqual(len(prem_fallback_videos), 1)
            self.assertEqual(prem_fallback_videos[0]["chat_id"], -1005877575309)

    def test_database_effective_output_channel_defaults_and_canal_off_override(self) -> None:
        async def _run() -> None:
            db = database.Database(Path(":memory:"))
            db._conn = _AwaitableExecuteConn()
            # Inicializar tablas usando el esquema real de Database.connect
            await db._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    added_by INTEGER NOT NULL DEFAULT 0,
                    added_at INTEGER NOT NULL,
                    custom_thumb_file_id TEXT,
                    send_as_document INTEGER NOT NULL DEFAULT 0,
                    auto_mode INTEGER NOT NULL DEFAULT 0,
                    default_options_json TEXT,
                    watermark_text TEXT NOT NULL DEFAULT '',
                    watermark_pos TEXT NOT NULL DEFAULT 'br',
                    output_channel_id INTEGER,
                    output_channel_title TEXT NOT NULL DEFAULT ''
                );
                """
            )
            default_gid = -1005877575309

            # Usuario nuevo sin /canal recibe el grupo predeterminado -1005877575309
            cid, title = await db.get_effective_output_channel(1001, default_gid)
            self.assertEqual(cid, default_gid)
            self.assertIn("-1005877575309", title)

            # /canal off guarda 0 y NO revierte al grupo predeterminado
            await db.set_output_channel(1001, None)
            self.assertEqual(await db.get_output_channel(1001), (None, ""))
            self.assertEqual(await db.get_effective_output_channel(1001, default_gid), (None, ""))

            # /canal <otro> usa el canal personalizado
            await db.set_output_channel(1001, -1009988776655, "Canal Privado")
            self.assertEqual(
                await db.get_effective_output_channel(1001, default_gid),
                (-1009988776655, "Canal Privado"),
            )
            await db.close()

        asyncio.run(_run())

    def test_multirange_direct_download_assembles_file_above_threshold(self) -> None:
        from core import uploader

        payload = bytes((i % 251 for i in range(900_000)))
        seen_ranges: list[str] = []

        class _HeadResp:
            status = 200
            headers = {
                "Accept-Ranges": "bytes",
                "Content-Length": str(len(payload)),
                "Content-Type": "video/mp4",
            }

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

        class _FakeContent:
            def __init__(self, chunk: bytes) -> None:
                self._chunk = chunk

            async def iter_chunked(self, _n: int):
                mid = len(self._chunk) // 2
                if mid > 0:
                    yield self._chunk[:mid]
                yield self._chunk[mid:]

        class _RangeResp:
            def __init__(self, rng: str) -> None:
                spec = rng.removeprefix("bytes=")
                s_str, e_str = spec.split("-", 1)
                s_i, e_i = int(s_str), int(e_str)
                piece = payload[s_i : e_i + 1]
                self.status = 206
                self.headers = {
                    "Content-Range": f"bytes {s_i}-{e_i}/{len(payload)}",
                    "Content-Length": str(len(piece)),
                }
                self.content = _FakeContent(piece)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

        class _MultiRangeSession:
            def __init__(self, *_a, **_kw) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

            def head(self, _url: str, **_kw):
                return _HeadResp()

            def get(self, _url: str, headers: dict | None = None, **_kw):
                rng = (headers or {}).get("Range", "")
                seen_ranges.append(rng)
                return _RangeResp(rng)

        async def _run() -> None:
            with (
                mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                mock.patch.object(uploader, "_MULTIRANGE_MIN_BYTES", 512_000),
                mock.patch.object(uploader, "_MULTIRANGE_CHUNK_BYTES", 256_000),
                mock.patch.object(uploader, "has_curl_cffi", return_value=False),
                mock.patch.object(uploader.aiohttp, "ClientSession", _MultiRangeSession),
                tempfile.TemporaryDirectory() as td,
            ):
                out_file = Path(td) / "ep_fast.mp4"
                got = await uploader._stream_direct_http_or_curl(
                    "https://cdn.example/ep_fast.mp4",
                    out_file,
                    {},
                    asyncio.Event(),
                    expected_size=len(payload),
                )
                self.assertEqual(got.read_bytes(), payload)

        asyncio.run(_run())
        self.assertEqual(len(seen_ranges), 4)
        self.assertEqual(seen_ranges[0], "bytes=0-255999")
        self.assertEqual(seen_ranges[-1], f"bytes=768000-{len(payload) - 1}")

    def test_fast_transfer_multi_session_distributes_parts_and_keeps_active_client_free(self) -> None:
        used_sessions: list[str] = []
        prog_updates: list[tuple[int, int]] = []

        class _FakeSession:
            def __init__(self, client, dc_id: int, auth_key: bytes, test_mode: bool, is_media: bool = True) -> None:
                self.client = client
                self.dc_id = dc_id
                self.auth_key = auth_key
                self.test_mode = test_mode
                self.is_media = is_media
                self.tag = f"extra_{len(client.spawned)}"
                client.spawned.append(self)

            async def start(self) -> None:
                return None

            async def stop(self) -> None:
                return None

            async def invoke(self, _req, sleep_threshold: int = 30):
                used_sessions.append(self.tag)
                return None

        class _BaseSess(_FakeSession):
            def __init__(self, client, dc_id: int) -> None:
                self.client = client
                self.dc_id = dc_id
                self.auth_key = b"k" * 32
                self.test_mode = False
                self.is_media = True
                self.tag = "base"

        class _MultiDCClient:
            def __init__(self) -> None:
                self.spawned: list[_FakeSession] = []
                self.base = _BaseSess(self, 2)
                self.session = types.SimpleNamespace(dc_id=2)
                self.main_invokes = 0

            async def get_media_session(self, _dc_id: int):
                return self.base

            async def invoke(self, _req, sleep_threshold: int = 30):
                self.main_invokes += 1
                return None

        async def _on_prog(done: int, total: int) -> None:
            prog_updates.append((done, total))

        async def _run() -> None:
            cli = _MultiDCClient()
            with (
                mock.patch.object(fast_transfer, "Session", _FakeSession),
                tempfile.TemporaryDirectory() as td,
            ):
                # Force `type(base_session) is Session` check with _FakeSession subclassing/matching
                cli.base = _FakeSession(cli, 2, b"k" * 32, False, is_media=True)
                cli.spawned.clear()
                cli.base.tag = "base"

                pool = fast_transfer.FastTransferPool(cli, workers=10)
                f_path = Path(td) / "multi_sess.mp4"
                f_path.write_bytes(b"\x01" * (3 * 1024 * 1024))
                await pool.upload_file_fast(f_path, on_progress=_on_prog)
                await pool.close()

                # Con workers=10 -> 5 sockets MTProto (1 base + 4 extras) y main client libre
                self.assertEqual(cli.main_invokes, 0)
                self.assertGreaterEqual(len(set(used_sessions)), 4)
                self.assertTrue(any(d == 3 * 1024 * 1024 for d, _ in prog_updates))

        asyncio.run(_run())

    def test_fast_transfer_evicts_dead_and_steers_away_from_failing_sockets(self) -> None:
        calls_by_tag: dict[str, int] = {}

        class _MockSession:
            def __init__(self, client, dc_id: int, auth_key: bytes, test_mode: bool, is_media: bool = True) -> None:
                self.client = client
                self.dc_id = dc_id
                self.auth_key = auth_key
                self.test_mode = test_mode
                self.is_media = is_media
                self.is_connected = True
                self.stopped = False
                self.fail_always = False
                self.tag = f"s_{len(client.spawned)}"
                client.spawned.append(self)

            async def start(self) -> None:
                return None

            async def stop(self) -> None:
                self.stopped = True

            async def invoke(self, _req, sleep_threshold: int = 30):
                calls_by_tag[self.tag] = calls_by_tag.get(self.tag, 0) + 1
                if self.fail_always:
                    raise RuntimeError("socket roto simulado")
                await asyncio.sleep(0.005)
                return None

        class _ClientDC:
            def __init__(self) -> None:
                self.spawned: list[_MockSession] = []
                self.base = _MockSession(self, 2, b"k" * 32, False, is_media=True)
                self.base.tag = "base"
                self.spawned.clear()
                self.session = types.SimpleNamespace(dc_id=2)

            async def get_media_session(self, _dc_id: int):
                return self.base

            async def invoke(self, _req, sleep_threshold: int = 30):
                calls_by_tag["main"] = calls_by_tag.get("main", 0) + 1
                return None

        async def _run() -> None:
            cli = _ClientDC()
            with (
                mock.patch.object(fast_transfer, "Session", _MockSession),
                mock.patch.object(fast_transfer.asyncio, "sleep", return_value=None),
                tempfile.TemporaryDirectory() as td,
            ):
                pool = fast_transfer.FastTransferPool(cli, workers=8)
                # Fuerza fallo constante en el primer socket auxiliar tras adquirirse
                sessions = await pool._acquire_sessions(2, cli)
                self.assertEqual(len(sessions), 4)
                bad_extra = sessions[1]
                bad_extra.fail_always = True

                # Archivo de 8 MiB (16 partes): una vez bad_extra acumula fallos queda marcado dead y deja de recibir partes
                f_path = Path(td) / "steer_test.mp4"
                f_path.write_bytes(b"\x02" * (8 * 1024 * 1024))
                res = await pool.upload_file_fast(f_path)
                self.assertEqual(res.parts, 16)
                # bad_extra no debe recibir la mayoría de los intentos (se retira tras fallos consecutivos)
                self.assertLessEqual(calls_by_tag.get(bad_extra.tag, 0), 5)

                # Si un socket cached se desconecta (is_connected=False), _acquire_sessions lo limpia y abre reemplazo
                bad_extra.is_connected = False
                refreshed = await pool._acquire_sessions(2, cli)
                self.assertTrue(bad_extra.stopped)
                self.assertEqual(len(refreshed), 4)
                self.assertNotIn(bad_extra, refreshed)
                await pool.close()

        asyncio.run(_run())

    def test_transfer_progress_tracker_sliding_window_dampens_initial_burst(self) -> None:
        fake_now = [100.0]
        with mock.patch.object(ui_helpers.time, "monotonic", side_effect=lambda: fake_now[0]):
            tracker = ui_helpers.TransferProgressTracker(window_sec=6.0)
            total = 200 * 1024 * 1024

            # Ráfaga inicial de 10 MiB en 0.3s por buffer TCP: aún no debe inflar a 33 MB/s
            fake_now[0] = 100.3
            spd0, _ = tracker.update(10 * 1024 * 1024, total)
            self.assertEqual(spd0, 0.0)

            # A los 2.0s con 20 MiB reales acumulados -> ~10 MB/s estables
            fake_now[0] = 102.0
            spd1, eta1 = tracker.update(20 * 1024 * 1024, total)
            self.assertAlmostEqual(spd1, 10 * 1024 * 1024, delta=1.5 * 1024 * 1024)
            self.assertGreater(eta1, 10.0)

            # Si cae a 2 MB/s sostenidos durante varios segundos, el tracker desciende suavemente sin congelarse
            for sec, mb in ((104.0, 24), (106.0, 28), (108.0, 32), (110.0, 36)):
                fake_now[0] = sec
                spd_cur, _ = tracker.update(mb * 1024 * 1024, total)
            self.assertLess(spd_cur, 4 * 1024 * 1024)
            self.assertGreater(spd_cur, 1.5 * 1024 * 1024)

    def test_fast_transfer_4_sockets_1mib_download_and_no_dht_utp(self) -> None:
        import os
        from core import torrent_downloader

        with tempfile.TemporaryDirectory() as td:
            env_patch = {
                "API_ID": "12345",
                "API_HASH": "hash",
                "BOT_TOKEN": "123:tok",
                "OWNER_ID": "1001",
                "MAX_CONCURRENT_JOBS": "2",
                "DATA_DIR": td,
                "WORK_DIR": td,
                "LINKS_DIR": td,
                "TORRENT_ENABLE_DHT": "0",
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                os.environ.pop("FAST_TRANSFER_WORKERS", None)
                os.environ.pop("FAST_TRANSFER_SOCKETS", None)
                cfg = config.BotConfig.from_env()

            self.assertEqual(cfg.max_concurrent_jobs, 1)
            self.assertEqual(cfg.fast_transfer_workers, 10)
            self.assertEqual(cfg.fast_transfer_sockets, 4)

        # Verifica 4 sockets MTProto rápidos, retiro limpio de socket roto y descarga 1 MiB
        class _MiniSess:
            def __init__(self, client, dc_id: int, auth_key: bytes, test_mode: bool, is_media: bool = True) -> None:
                self.client = client
                self.dc_id = dc_id
                self.auth_key = auth_key
                self.test_mode = test_mode
                self.is_media = is_media
                self.stopped = False
                self.fail = False
                self.calls = 0
                client.spawned.append(self)

            async def start(self) -> None:
                return None

            async def stop(self) -> None:
                self.stopped = True

            async def invoke(self, req, sleep_threshold: int = 30):
                self.calls += 1
                if self.fail:
                    raise RuntimeError("broken aux")
                await asyncio.sleep(0.001)
                if hasattr(req, "offset") and hasattr(req, "limit"):
                    return types.SimpleNamespace(bytes=b"Z" * int(req.limit))
                return None

        class _MiniClient:
            def __init__(self) -> None:
                self.spawned: list[_MiniSess] = []
                self.base = _MiniSess(self, 2, b"x" * 32, False, is_media=True)
                self.spawned.clear()
                self.session = types.SimpleNamespace(dc_id=2)

            async def get_media_session(self, _dc_id: int):
                return self.base

            async def invoke(self, _req, sleep_threshold: int = 30):
                return None

        async def _check_pool() -> None:
            cli = _MiniClient()
            with (
                mock.patch.object(fast_transfer, "Session", _MiniSess),
                mock.patch.object(fast_transfer.asyncio, "sleep", return_value=None),
                tempfile.TemporaryDirectory() as td,
            ):
                pool = fast_transfer.FastTransferPool(cli, workers=10, max_sockets=4)
                sess_list = await pool._acquire_sessions(2, cli)
                self.assertEqual(len(sess_list), 4)
                aux_sess = sess_list[1]
                aux_sess.fail = True

                f_p = Path(td) / "small_big.mp4"
                f_p.write_bytes(b"\x00" * (4 * 1024 * 1024))
                await pool.upload_file_fast(f_p)
                self.assertLessEqual(aux_sess.calls, 2)
                await pool._retire_dead_sessions([aux_sess])
                self.assertTrue(aux_sess.stopped)
                self.assertEqual(len(pool._media_sessions[(id(cli), 2)]), 3)

                # Verifica descarga MTProto de 6 MiB con bloques de 1 MiB
                fake_ft = types.SimpleNamespace(
                    VIDEO="video",
                    DOCUMENT="document",
                    AUDIO="audio",
                    ANIMATION="animation",
                )
                fake_fid = types.SimpleNamespace(
                    media_id=99,
                    access_hash=88,
                    file_reference=b"ref",
                    dc_id=2,
                    file_type=fake_ft.DOCUMENT,
                )
                msg = types.SimpleNamespace(
                    video=None,
                    document=types.SimpleNamespace(file_id="fid_6m", file_size=6 * 1024 * 1024),
                    audio=None,
                    animation=None,
                )
                dl_dest = Path(td) / "downloaded_6m.mp4"
                with (
                    mock.patch.object(fast_transfer, "FileType", fake_ft),
                    mock.patch.object(fast_transfer, "FileId", types.SimpleNamespace(decode=lambda _fid: fake_fid)),
                ):
                    await pool.download_media_fast(msg, dl_dest)
                self.assertEqual(dl_dest.stat().st_size, 6 * 1024 * 1024)
                self.assertEqual(dl_dest.read_bytes()[:8], b"Z" * 8)
                await pool.close()

        asyncio.run(_check_pool())

        # Verifica que libtorrent arranque sin DHT ni uTP y tope 30 peers / 8 conn/s
        captured_settings: list[dict] = []

        class _FakeHandle:
            def status(self):
                return types.SimpleNamespace(has_metadata=False)

        class _FakeLT:
            class storage_mode_t:
                storage_mode_sparse = 0

            @staticmethod
            def session(settings: dict):
                captured_settings.append(dict(settings))
                return types.SimpleNamespace(
                    add_torrent=lambda _p: _FakeHandle(),
                    remove_torrent=lambda _h: None,
                )

            @staticmethod
            def parse_magnet_uri(_s: str):
                return types.SimpleNamespace(save_path="", storage_mode=0)

        async def _check_torrent() -> None:
            cancel_ev = asyncio.Event()
            cancel_ev.set()
            with (
                mock.patch.object(torrent_downloader, "has_libtorrent", return_value=True),
                mock.patch.dict(sys.modules, {"libtorrent": _FakeLT}),
                tempfile.TemporaryDirectory() as td,
            ):
                with self.assertRaises(torrent_downloader.JobCancelledError):
                    await torrent_downloader.download_torrent_or_magnet(
                        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                        Path(td),
                        lambda: 10 * 1024**3,
                        cancel_ev,
                    )

        asyncio.run(_check_torrent())
        self.assertEqual(len(captured_settings), 1)
        st = captured_settings[0]
        self.assertFalse(st["enable_dht"])
        self.assertFalse(st["enable_outgoing_utp"])
        self.assertFalse(st["enable_incoming_utp"])
        self.assertEqual(st["connections_limit"], 30)
        self.assertEqual(st["connection_speed"], 8)

    def test_doctor_antiflood_diagnostics_and_fatal_supervisor_stop(self) -> None:
        import supervisor
        from core.module_auditor import (
            collect_antiflood_snapshot,
            collect_dependency_doctor,
            format_antiflood_report,
            format_doctor_report,
        )

        with tempfile.TemporaryDirectory() as td:
            cfg = config.BotConfig(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                owner_id=1001,
                work_dir=Path(td),
                bin_dir=Path(td),
                data_dir=Path(td),
                workspace_dir=Path(td),
            )
            snap = collect_antiflood_snapshot(cfg)
            self.assertEqual(snap["max_concurrent_jobs"], 1)
            self.assertEqual(snap["mtproto_sockets"], 4)
            self.assertEqual(snap["mtproto_workers"], 10)
            self.assertEqual(snap["http_workers"], 6)
            self.assertEqual(snap["ytdlp_fragments"], 8)
            self.assertFalse(snap["torrent_utp"])
            anti_txt = format_antiflood_report(snap)
            self.assertIn("MTProto Telegram", anti_txt)
            self.assertIn("4 sockets / 10 en vuelo", anti_txt)

            doc = collect_dependency_doctor(cfg)
            self.assertTrue(doc["disk_writable"])
            doc_txt = format_doctor_report(doc)
            self.assertIn("DOCTOR PTERODACTYL", doc_txt)
            self.assertIn("TgCrypto=", doc_txt)

        self.assertTrue(supervisor._is_fatal_boot_error("Faltan variables de entorno obligatorias: BOT_TOKEN"))
        self.assertTrue(supervisor._is_fatal_boot_error("hydrogram.errors.AccessTokenInvalid"))
        self.assertFalse(supervisor._is_fatal_boot_error("Timeout connecting to Telegram DC"))


if __name__ == "__main__":
    unittest.main()
