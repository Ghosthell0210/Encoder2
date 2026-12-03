"""Tests para rechazo de proxies MTProto, enlaces directos Gofile, guardia anti-HTML y flujo Leech de documentos."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


class _StubFilter:
    def __init__(self, kind: str, commands=None) -> None:
        self.kind = kind
        self.commands = [commands] if isinstance(commands, str) else list(commands or [])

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


def _ensure_stubs() -> None:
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
            ps.virtual_memory = lambda: types.SimpleNamespace(used=1024**3, total=4 * 1024**3)
            ps.Process = lambda: types.SimpleNamespace(
                pid=1,
                memory_info=lambda: types.SimpleNamespace(rss=64 * 1024**2),
                children=lambda recursive=True: [],
                cpu_percent=lambda interval=None: 1.0,
            )
            sys.modules["psutil"] = ps

    if "hydrogram" not in sys.modules:
        h = types.ModuleType("hydrogram")
        h.__path__ = []
        h.Client = object
        h.filters = _make_stub_filters()
        sys.modules["hydrogram"] = h

        h_enums = types.ModuleType("hydrogram.enums")
        h_enums.ParseMode = types.SimpleNamespace(MARKDOWN="markdown", HTML="html", DISABLED="disabled")
        h_enums.ChatType = types.SimpleNamespace(PRIVATE="private")
        sys.modules["hydrogram.enums"] = h_enums

        h_err = types.ModuleType("hydrogram.errors")
        h_err.FloodWait = type("FloodWait", (Exception,), {})
        h_err.BadRequest = type("BadRequest", (Exception,), {})
        h_err.MessageNotModified = type("MessageNotModified", (Exception,), {})
        for err_cls in (
            "PasswordHashInvalid",
            "PhoneCodeExpired",
            "PhoneCodeInvalid",
            "PhoneNumberInvalid",
            "SessionPasswordNeeded",
        ):
            setattr(h_err, err_cls, type(err_cls, (Exception,), {}))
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

    h_mod = sys.modules["hydrogram"]
    if not hasattr(h_mod, "filters") or not hasattr(getattr(h_mod.filters, "private", None), "__and__"):
        h_mod.filters = _make_stub_filters()


_ensure_stubs()

from core import host_extractors, net_guard, ui_helpers, uploader  # noqa: E402
from handlers.admin_handlers import register_admin_handlers  # noqa: E402


class TestProxyGofileAndNonVideo(unittest.TestCase):
    def setUp(self) -> None:
        net_guard.get_net_guard().reset_state()

    def tearDown(self) -> None:
        net_guard.get_net_guard().reset_state()

    def test_mtproto_proxy_links_rejected_and_http_socks5_accepted(self) -> None:
        mtproto_urls = [
            "https://t.me/webproxy?server=zov.anixart.my%2Fed890cfffb18&secret=cN3aE4axB7HZCyHGw5UQXvRQ",
            "https://t.me/proxy?server=1.2.3.4&port=443&secret=dd00001122",
            "tg://proxy?server=1.2.3.4&port=443&secret=abc123",
        ]
        for bad in mtproto_urls:
            self.assertTrue(net_guard.is_mtproto_proxy_url(bad), bad)
            with self.assertRaises(ValueError) as ctx:
                net_guard.validate_proxy_url(bad)
            self.assertIn("MTProto", str(ctx.exception))

        self.assertEqual(
            net_guard.validate_proxy_url("http://u:p@203.0.113.10:8080"),
            "http://u:p@203.0.113.10:8080",
        )
        self.assertEqual(
            net_guard.validate_proxy_url("socks5://203.0.113.11:1080"),
            "socks5://203.0.113.11:1080",
        )

        # /proxy set con enlace MTProto no guarda en DB y responde aviso
        handlers_map: dict[str, object] = {}

        class _FakeApp:
            def on_message(self, filt, group: int = 0):
                def _dec(fn):
                    for c in getattr(filt, "commands", ()):
                        handlers_map[c] = fn
                    return fn
                return _dec

            def on_callback_query(self, _filt):
                return lambda fn: fn

        settings: dict[str, str] = {}

        class _FakeDB:
            async def get_all_settings(self):
                return dict(settings)

            async def set_setting(self, k: str, v: str) -> None:
                settings[k] = v

        class _FakeQueue:
            concurrency_limit = 1

            def get_queue_snapshot(self):
                return [], []

            def threads_per_job(self):
                return 2

        cfg = types.SimpleNamespace(
            owner_id=1001,
            max_cpu_threads=2,
            large_file_uploader="gofile",
            work_dir=Path(tempfile.gettempdir()),
            data_dir=Path(tempfile.gettempdir()),
            base_dir=BOT_ROOT,
            dump_chat_id=0,
        )
        register_admin_handlers(
            _FakeApp(),
            cfg,
            _FakeDB(),
            _FakeQueue(),
            types.SimpleNamespace(login_in_progress=False, status_label=lambda: "OFF"),
        )
        replies: list[str] = []

        class _Msg:
            from_user = types.SimpleNamespace(id=1001)
            text = "/proxy set https://t.me/webproxy?server=zov.anixart.my%2Fed890cfffb18&secret=cN3aE4axB7HZCyHGw5UQXvRQ"

            async def reply_text(self, txt: str, **_kw):
                replies.append(txt)
                return self

        asyncio.run(handlers_map["proxy"](None, _Msg()))
        self.assertEqual(settings, {})
        self.assertTrue(replies and "MTProto" in replies[0])

    def test_gofile_store_direct_url_extracts_token_and_probe_marks_non_video(self) -> None:
        gofile_zip = (
            "https://store1.gofile.io/download/web/7ab038f3-bbc6-4c75-83b9-9762fc206d10/"
            "HyperOS4_lancelot_CrimsonV2_Final_Recovery-Rom_shreym09.zip"
        )
        with (
            mock.patch.dict("os.environ", {"GOFILE_TOKEN": ""}),
            mock.patch.object(
                host_extractors,
                "_http_post_json",
                return_value={"status": "ok", "data": {"token": "guest_tok_xyz"}},
            ),
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "sniff_web_media", side_effect=AssertionError("No debe usar Playwright en Gofile")),
            tempfile.TemporaryDirectory() as td,
        ):
            ext = asyncio.run(host_extractors.resolve_host_link(gofile_zip))
            assert ext is not None
            self.assertEqual(ext.host, "gofile")
            self.assertEqual(ext.direct_url, gofile_zip)
            self.assertEqual(
                ext.filename,
                "HyperOS4_lancelot_CrimsonV2_Final_Recovery-Rom_shreym09.zip",
            )
            self.assertEqual(ext.headers["Cookie"], "accountToken=guest_tok_xyz")
            self.assertEqual(ext.headers["Referer"], "https://gofile.io/")

            probe = asyncio.run(uploader.probe_url_info(gofile_zip, Path(td)))
            self.assertTrue(probe.is_direct_file)
            self.assertTrue(probe.is_non_video)
            self.assertEqual(
                probe.filename,
                "HyperOS4_lancelot_CrimsonV2_Final_Recovery-Rom_shreym09.zip",
            )
            self.assertEqual(probe.qualities, [])

    def test_html_response_rejected_on_head_and_stream_while_real_zip_succeeds(self) -> None:
        zip_url = "https://store1.gofile.io/download/web/abc123/firmware.zip"

        class _FakeResp:
            def __init__(self, status: int, headers: dict[str, str], chunks: list[bytes]) -> None:
                self.status = status
                self.headers = headers
                self._chunks = chunks

                class _Content:
                    def __init__(self, c):
                        self._c = c

                    async def iter_chunked(self, _n: int):
                        for item in self._c:
                            yield item

                self.content = _Content(chunks)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

        def _make_session(resp: _FakeResp):
            class _Sess:
                def __init__(self, *_a, **_kw) -> None:
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return None

                def head(self, *_a, **_kw):
                    return resp

                def get(self, *_a, **_kw):
                    return resp

            return _Sess

        with (
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "has_curl_cffi", return_value=False),
            tempfile.TemporaryDirectory() as td,
        ):
            # 1) HEAD con Content-Type text/html devuelve is_direct=False aunque termine en .zip
            html_head = _FakeResp(200, {"Content-Type": "text/html; charset=utf-8", "Content-Length": "148580"}, [])
            with mock.patch.object(uploader.aiohttp, "ClientSession", _make_session(html_head)):
                ok, sz, _ = asyncio.run(uploader._head_direct_url(zip_url))
                self.assertFalse(ok)
                self.assertEqual(sz, 0)

            # 2) GET con Content-Type text/html aborta antes de guardar
            html_get = _FakeResp(200, {"Content-Type": "text/html"}, [b"<html>blocked</html>"])
            out_zip = Path(td) / "firmware.zip"
            with (
                mock.patch.object(uploader.aiohttp, "ClientSession", _make_session(html_get)),
                self.assertRaises(uploader.HtmlInsteadOfFileError),
            ):
                asyncio.run(uploader._stream_direct_http_or_curl(zip_url, out_zip, {}, asyncio.Event()))
            self.assertFalse(out_zip.exists())

            # 3) GET con MIME ambiguo pero cuerpo HTML aborta y elimina temporal
            spoof_get = _FakeResp(
                200,
                {"Content-Type": "application/octet-stream"},
                [b"<!DOCTYPE html><html><title>Gofile</title></html>"],
            )
            with (
                mock.patch.object(uploader.aiohttp, "ClientSession", _make_session(spoof_get)),
                self.assertRaises(uploader.HtmlInsteadOfFileError),
            ):
                asyncio.run(uploader._stream_direct_http_or_curl(zip_url, out_zip, {}, asyncio.Event()))
            self.assertFalse(out_zip.exists())

            # 4) GET con ZIP binario real descarga intacto
            real_zip_bytes = b"PK\x03\x04dummyzipdata"
            ok_get = _FakeResp(
                200,
                {"Content-Type": "application/zip", "Content-Length": str(len(real_zip_bytes))},
                [real_zip_bytes],
            )
            with mock.patch.object(uploader.aiohttp, "ClientSession", _make_session(ok_get)):
                res_path = asyncio.run(uploader._stream_direct_http_or_curl(zip_url, out_zip, {}, asyncio.Event()))
                self.assertEqual(res_path.read_bytes(), real_zip_bytes)

    def test_non_video_classification_and_leech_document_only_keyboard(self) -> None:
        self.assertTrue(uploader.is_non_video_file("HyperOS4_Recovery.zip"))
        self.assertTrue(uploader.is_non_video_file("rom.7z"))
        self.assertTrue(uploader.is_non_video_file("", "https://example.org/files/backup.rar"))
        self.assertFalse(uploader.is_non_video_file("capitulo_114.mp4"))
        self.assertFalse(uploader.is_non_video_file("", "https://cdn.example/video.m3u8"))

        kb = ui_helpers.build_url_quality_keyboard("job1", [], is_non_video=True)
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertEqual(callbacks, ["urlq:raw:job1:0", "urlq:cancel:job1"])
        self.assertFalse(any(":comp:" in cb for cb in callbacks))

    def test_gofile_html_recovery_refreshes_session_and_falls_back_to_browser(self) -> None:
        page_url = "https://gofile.io/d/folder123"
        cdn_old = "https://store1.gofile.io/download/web/old-uuid/demo.mp4"
        cdn_new = "https://store2.gofile.io/download/web/new-uuid/demo.mp4"

        res_old = host_extractors.ExtractedHostLink(
            host="gofile",
            direct_url=cdn_old,
            filename="demo.mp4",
            headers={"Cookie": "accountToken=stale_tok", "Referer": "https://gofile.io/"},
            size_bytes=12,
        )
        res_new = host_extractors.ExtractedHostLink(
            host="gofile",
            direct_url=cdn_new,
            filename="demo.mp4",
            headers={"Cookie": "accountToken=fresh_tok", "Referer": "https://gofile.io/"},
            size_bytes=12,
        )

        # Caso 1: primer intento CDN devuelve HTML, se invalida caché, re-resuelve y el segundo intento funciona
        stream_calls: list[tuple[str, str]] = []

        async def _fake_stream(u: str, out_p: Path, hdrs: dict, *_a, **_kw):
            stream_calls.append((u, hdrs.get("Cookie", "")))
            if u == cdn_old:
                raise uploader.HtmlInsteadOfFileError(uploader._html_error_message(u))
            out_p.write_bytes(b"MP4REALBYTES")
            return out_p

        with (
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "resolve_host_link", side_effect=[res_old, res_new]) as res_mock,
            mock.patch.object(uploader, "_head_direct_url", return_value=(True, 12, "demo.mp4")),
            mock.patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
            mock.patch.object(uploader, "invalidate_gofile_cache") as inv_mock,
            tempfile.TemporaryDirectory() as td,
        ):
            out_path = asyncio.run(
                uploader.download_from_url(page_url, Path(td), Path(td), asyncio.Event())
            )
            self.assertEqual(out_path.read_bytes(), b"MP4REALBYTES")
            self.assertEqual(res_mock.call_count, 2)
            inv_mock.assert_called_once_with(page_url)
            self.assertEqual(
                stream_calls,
                [(cdn_old, "accountToken=stale_tok"), (cdn_new, "accountToken=fresh_tok")],
            )

        # Caso 2: si ambos intentos CDN devuelven HTML, rescata mediante Chromium (download_gofile_via_browser)
        from core import gofile_browser

        async def _always_html(*_a, **_kw):
            raise uploader.HtmlInsteadOfFileError(uploader._html_error_message(cdn_old))

        async def _fake_browser_dl(u: str, out_p: Path, **_kw):
            self.assertEqual(u, page_url)
            out_p.write_bytes(b"BROWSER_OK")
            return out_p

        with (
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "resolve_host_link", side_effect=[res_old, res_new]),
            mock.patch.object(uploader, "_head_direct_url", return_value=(False, 0, "")),
            mock.patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_always_html),
            mock.patch.object(gofile_browser, "download_gofile_via_browser", side_effect=_fake_browser_dl),
            tempfile.TemporaryDirectory() as td,
        ):
            out_path = asyncio.run(
                uploader.download_from_url(page_url, Path(td), Path(td), asyncio.Event())
            )
            self.assertEqual(out_path.read_bytes(), b"BROWSER_OK")

    def test_probe_gofile_error_propagates_instead_of_faking_direct_file(self) -> None:
        with (
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "_probe_host_folder", return_value=None),
            mock.patch.object(
                uploader,
                "resolve_host_link",
                side_effect=host_extractors.GofileError("El enlace de GoFile no existe o fue eliminado."),
            ),
            tempfile.TemporaryDirectory() as td,
            self.assertRaises(host_extractors.GofileError),
        ):
            asyncio.run(uploader.probe_url_info("https://gofile.io/d/notfound1", Path(td)))


    def test_split_file_parts_and_uploader_split_preference(self) -> None:
        from core.media_tools import split_file_parts

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "large.zip"
            p.write_bytes(b"A" * (10 * 1024 * 1024))
            parts = asyncio.run(split_file_parts(p, Path(td) / "parts", max_part_bytes=3 * 1024 * 1024))
            self.assertGreater(len(parts), 1)
            self.assertTrue(all(sp.is_file() for sp in parts))
            total_sz = sum(sp.stat().st_size for sp in parts)
            self.assertEqual(total_sz, 10 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
