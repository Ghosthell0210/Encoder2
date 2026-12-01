"""Tests unitarios para NetGuard (anti-bloqueo, cookies, DNS+DoH, proxies) y comandos /restart, /reiniciar, /proxy."""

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


class _StubFilter:
    def __init__(self, kind: str, commands=None) -> None:
        self.kind = kind
        self.commands = (
            [commands] if isinstance(commands, str) else list(commands or [])
        )

    def __and__(self, other: object) -> "_StubFilter":
        return _StubFilter("and", self.commands)

    def __invert__(self) -> "_StubFilter":
        return _StubFilter("not", self.commands)


def _make_stub_filters() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        command=lambda cmd: _StubFilter("command", cmd),
        regex=lambda pat: _StubFilter("regex"),
        private=_StubFilter("private"),
        text=_StubFilter("text"),
    )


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
            h.filters = _make_stub_filters()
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

    h_mod = sys.modules["hydrogram"]
    if not hasattr(h_mod, "filters") or not hasattr(getattr(h_mod.filters, "private", None), "__and__"):
        h_mod.filters = _make_stub_filters()
    h_types_mod = sys.modules.get("hydrogram.types")
    if h_types_mod is not None:
        if not hasattr(h_types_mod, "Message"):
            h_types_mod.Message = object
        if not hasattr(h_types_mod, "CallbackQuery"):
            h_types_mod.CallbackQuery = object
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


_ensure_external_stubs()

from core import net_guard, uploader, web_sniffer  # noqa: E402
from handlers.admin_handlers import register_admin_handlers  # noqa: E402


class TestNetGuard(unittest.TestCase):
    def setUp(self) -> None:
        net_guard.get_net_guard().reset_state()
        web_sniffer.clear_failed_dns_cache()

    def tearDown(self) -> None:
        net_guard.get_net_guard().reset_state()
        web_sniffer.clear_failed_dns_cache()

    def test_domain_pacing_backoff_and_cookie_jar(self) -> None:
        guard = net_guard.NetGuard(min_delay_sec=3.0, jitter_max_sec=0.0, base_backoff_sec=4.0, max_backoff_sec=10.0)
        self.assertEqual(net_guard.normalize_domain_key("https://old.donghualife.com/ep/1"), "donghualife.com")
        self.assertEqual(net_guard.normalize_domain_key("https://www.seriesdonghua.com/ep/1"), "seriesdonghua.com")

        guard.update_cookies(
            "https://seriesdonghua.com/ep/1",
            [{"name": "cf_clearance", "value": "tok_abc", "domain": "seriesdonghua.com", "path": "/"}],
        )
        self.assertEqual(guard.get_cookies_for_url("https://www.seriesdonghua.com/ep/2"), {"cf_clearance": "tok_abc"})

        sleeps: list[float] = []

        async def _fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        async def _run() -> None:
            with mock.patch.object(net_guard.asyncio, "sleep", side_effect=_fake_sleep):
                await guard.acquire_domain_slot("https://seriesdonghua.com/ep/1")
                await guard.acquire_domain_slot("https://seriesdonghua.com/ep/2")
                self.assertEqual(len(sleeps), 1)
                self.assertGreater(sleeps[0], 2.5)

                b1 = guard.report_domain_block("https://seriesdonghua.com/ep/2", status_code=429)
                b2 = guard.report_domain_block("https://seriesdonghua.com/ep/2", status_code=403)
                b3 = guard.report_domain_block("https://seriesdonghua.com/ep/2", status_code=403)
                self.assertEqual((b1, b2, b3), (4.0, 8.0, 10.0))

                guard.report_domain_success("https://seriesdonghua.com/ep/2")
                self.assertEqual(guard.get_domain_cooldown_remaining("https://seriesdonghua.com/ep/2"), 0.0)

        asyncio.run(_run())

    def test_proxy_masking_rotation_playwright_and_ytdlp_flag(self) -> None:
        raw_pool = "http://alice:super_secret_pw@10.0.0.1:8080, socks5://bob:another_pw@10.0.0.2:1080"
        configured = net_guard.configure_proxies(raw_pool)
        self.assertEqual(len(configured), 2)
        self.assertEqual(net_guard.mask_proxy_url(configured[0]), "http://alice:***@10.0.0.1:8080")
        self.assertEqual(net_guard.mask_proxy_url(configured[1]), "socks5://bob:***@10.0.0.2:1080")
        self.assertNotIn("super_secret_pw", str(net_guard.get_net_guard().proxy_status_summary()))

        p1 = net_guard.get_active_proxy()
        self.assertEqual(p1, "http://alice:super_secret_pw@10.0.0.1:8080")
        p2 = net_guard.rotate_proxy(p1, reason="HTTP 429")
        self.assertEqual(p2, "socks5://bob:another_pw@10.0.0.2:1080")

        pw_cfg = net_guard.playwright_proxy_config(p2)
        self.assertEqual(pw_cfg, {"server": "socks5://10.0.0.2:1080", "username": "bob", "password": "another_pw"})

        captured_cmd: list[str] = []

        class _FakeProc:
            stdout = types.SimpleNamespace(readline=lambda: asyncio.sleep(0, result=b""))

            async def wait(self) -> int:
                return 1

        async def _fake_exec(*cmd, **_kw):
            captured_cmd.extend(str(c) for c in cmd)
            return _FakeProc()

        with (
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_exec),
            tempfile.TemporaryDirectory() as td,
        ):
            asyncio.run(
                uploader._run_ytdlp_download(
                    "yt-dlp",
                    "https://rumble.com/embed/v75s1xa/",
                    Path(td),
                    asyncio.Event(),
                    1080,
                    {},
                )
            )
        idx = captured_cmd.index("--proxy")
        self.assertEqual(captured_cmd[idx + 1], "socks5://bob:another_pw@10.0.0.2:1080")

    def test_dns_timeout_recovers_with_doh_and_bypasses_when_proxy_active(self) -> None:
        async def _run() -> None:
            loop = asyncio.get_running_loop()

            async def _timeout_getaddrinfo(*_a, **_kw):
                raise asyncio.TimeoutError()

            # 1) Si getaddrinfo da TimeoutError pero DoH resuelve, no bloquea el host
            with (
                mock.patch.object(loop, "getaddrinfo", side_effect=_timeout_getaddrinfo),
                mock.patch.object(web_sniffer, "resolve_host_doh", return_value=["104.21.10.20"]),
            ):
                ok = await web_sniffer._host_resolves_dns("https://seriesdonghua.com/doupo-cangqiong-7-episodio-114/")
                self.assertTrue(ok)
                self.assertNotIn("seriesdonghua.com", web_sniffer._FAILED_DNS_CACHE)

            # 2) Si hay proxy configurado, evita el bloqueo local de DNS
            net_guard.configure_proxies("http://127.0.0.1:8888")
            with mock.patch.object(loop, "getaddrinfo", side_effect=AssertionError("No debe consultar DNS local con proxy")):
                ok_proxy = await web_sniffer._host_resolves_dns("https://seriesdonghua.com/ep/1")
                self.assertTrue(ok_proxy)

        asyncio.run(_run())


class _FakeMessage:
    def __init__(self, user_id: int, text: str) -> None:
        self.from_user = types.SimpleNamespace(id=user_id, username="user")
        self.text = text
        self.replies: list[tuple[str, object]] = []
        self.edits: list[tuple[str, object]] = []

    async def reply_text(self, text: str, **kw):
        self.replies.append((text, kw.get("reply_markup")))
        return self

    async def edit_text(self, text: str, **kw):
        self.edits.append((text, kw.get("reply_markup")))
        return self


class _FakeCallbackQuery:
    def __init__(self, user_id: int, data: str, msg: _FakeMessage) -> None:
        self.from_user = types.SimpleNamespace(id=user_id)
        self.data = data
        self.message = msg
        self.answers: list[tuple[str, bool]] = []

    async def answer(self, text: str = "", show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))


class _FakeApp:
    def __init__(self) -> None:
        self.msg_handlers: list[tuple[object, object]] = []
        self.cb_handlers: list[tuple[object, object]] = []

    def on_message(self, filt, group: int = 0):
        def _dec(fn):
            self.msg_handlers.append((filt, fn))
            return fn
        return _dec

    def on_callback_query(self, filt):
        def _dec(fn):
            self.cb_handlers.append((filt, fn))
            return fn
        return _dec

    def find_command(self, name: str):
        for filt, fn in self.msg_handlers:
            if getattr(filt, "kind", None) == "command" and name in getattr(filt, "commands", ()):
                return fn
            if isinstance(filt, tuple) and filt[0] == "command":
                cmds = [filt[1]] if isinstance(filt[1], str) else list(filt[1])
                if name in cmds:
                    return fn
        raise KeyError(name)

    def find_callback(self):
        return self.cb_handlers[0][1]


class TestRestartAndProxyCommands(unittest.TestCase):
    def setUp(self) -> None:
        net_guard.get_net_guard().reset_state()

    def tearDown(self) -> None:
        net_guard.get_net_guard().reset_state()

    def _build_harness(self, active_jobs=None, pending_jobs=None):
        app = _FakeApp()
        settings: dict[str, str] = {}
        restart_calls = 0

        class _FakeDB:
            async def get_all_settings(self):
                return dict(settings)

            async def get_setting(self, k: str, default: str = ""):
                return settings.get(k, default)

            async def set_setting(self, k: str, v: str) -> None:
                settings[k] = v

        class _FakeQueue:
            concurrency_limit = 1

            def get_queue_snapshot(self):
                return list(active_jobs or []), list(pending_jobs or [])

            def active_job_pids(self):
                return {}

            def threads_per_job(self):
                return 4

        async def _on_restart() -> None:
            nonlocal restart_calls
            restart_calls += 1

        cfg = types.SimpleNamespace(
            owner_id=1001,
            max_cpu_threads=4,
            large_file_uploader="gofile",
            work_dir=Path(tempfile.gettempdir()),
            data_dir=Path(tempfile.gettempdir()),
            base_dir=BOT_ROOT,
            dump_chat_id=0,
        )
        user_session = types.SimpleNamespace(login_in_progress=False, status_label=lambda: "Inactiva")
        register_admin_handlers(
            app,
            cfg,
            _FakeDB(),
            _FakeQueue(),
            user_session,
            on_restart_requested=_on_restart,
        )
        return app, settings, lambda: restart_calls

    def test_restart_and_reiniciar_owner_only_and_confirm_when_queue_busy(self) -> None:
        job = types.SimpleNamespace(job_id="ab12cd34", filename="Ep114.mp4", stage="Descargando")
        app, _, get_restarts = self._build_harness(active_jobs=[job], pending_jobs=[])
        cmd_restart = app.find_command("restart")
        cmd_reiniciar = app.find_command("reiniciar")
        cb_admin = app.find_callback()

        async def _run() -> None:
            with mock.patch("handlers.admin_handlers.asyncio.sleep", return_value=None):
                # 1) Usuario no dueño ignorado
                stranger_msg = _FakeMessage(9999, "/restart")
                await cmd_restart(app, stranger_msg)
                self.assertEqual(stranger_msg.replies, [])
                self.assertEqual(get_restarts(), 0)

                # 2) Dueño con cola activa recibe advertencia y botones
                owner_msg = _FakeMessage(1001, "/reiniciar")
                await cmd_reiniciar(app, owner_msg)
                self.assertEqual(get_restarts(), 0)
                self.assertEqual(len(owner_msg.replies), 1)
                txt, kb = owner_msg.replies[0]
                self.assertIn("Hay trabajos en curso", txt)
                self.assertIn("Ep114.mp4", txt)
                confirm_cb = kb.inline_keyboard[0][0].callback_data
                cancel_cb = kb.inline_keyboard[1][0].callback_data
                self.assertTrue(confirm_cb.startswith("adm:restart_confirm:"))

                # 3) Cancelar deja la cola intacta
                q_cancel = _FakeCallbackQuery(1001, cancel_cb, owner_msg)
                await cb_admin(app, q_cancel)
                self.assertEqual(get_restarts(), 0)
                self.assertIn("Reinicio cancelado", owner_msg.edits[-1][0])

                # 4) Nueva petición y confirmar sí dispara reinicio
                owner_msg2 = _FakeMessage(1001, "/restart")
                await cmd_restart(app, owner_msg2)
                confirm_cb2 = owner_msg2.replies[0][1].inline_keyboard[0][0].callback_data
                q_confirm = _FakeCallbackQuery(1001, confirm_cb2, owner_msg2)
                await cb_admin(app, q_confirm)
                self.assertEqual(get_restarts(), 1)

                # 5) Atajo /reiniciar forzar reinicia directo
                force_msg = _FakeMessage(1001, "/reiniciar forzar")
                await cmd_reiniciar(app, force_msg)
                self.assertEqual(get_restarts(), 2)

        asyncio.run(_run())

    def test_restart_empty_queue_restarts_immediately_and_proxy_command_masks_secret(self) -> None:
        app, settings, get_restarts = self._build_harness(active_jobs=[], pending_jobs=[])
        cmd_restart = app.find_command("restart")
        cmd_proxy = app.find_command("proxy")

        async def _run() -> None:
            with mock.patch("handlers.admin_handlers.asyncio.sleep", return_value=None):
                msg_empty = _FakeMessage(1001, "/restart")
                await cmd_restart(app, msg_empty)
                self.assertEqual(get_restarts(), 1)
                self.assertIn("Reiniciando bot ahora", msg_empty.replies[0][0])

                px_set = _FakeMessage(1001, "/proxy set http://alice:top_secret_pass@198.51.100.10:8080")
                await cmd_proxy(app, px_set)
                self.assertEqual(settings["web_proxy_pool"], "http://alice:top_secret_pass@198.51.100.10:8080")
                self.assertNotIn("top_secret_pass", px_set.replies[0][0])
                self.assertIn("alice:***@198.51.100.10:8080", px_set.replies[0][0])

                px_off = _FakeMessage(1001, "/proxy off")
                await cmd_proxy(app, px_off)
                self.assertEqual(settings["web_proxy_pool"], "")
                self.assertEqual(net_guard.get_active_proxy(), None)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
