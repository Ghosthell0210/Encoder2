"""Pruebas de regresión para uploader.py y fast_transfer.py."""

from __future__ import annotations

import asyncio
import importlib
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_external_stubs() -> None:
    """Provee stubs mínimos de librerías externas si no están instaladas en el entorno de test."""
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
                text=a[0] if a else kw.get("text", ""), callback_data=kw.get("callback_data", "")
            )
            h_types.InlineKeyboardMarkup = lambda rows, *a, **kw: types.SimpleNamespace(inline_keyboard=rows)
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

from core import (  # noqa: E402
    archive_tools,
    compucalitv,
    fast_transfer,
    git_updater,
    host_extractors,
    resource_monitor,
    series_extractor,
    ui_helpers,
    uploader,
    web_sniffer,
)


class TestRegression(unittest.TestCase):
    def test_probe_rumble_style_json_without_vcodec_and_with_timeline(self) -> None:
        rumble_json = {
            "id": "rumble123",
            "title": "Episodio Rumble",
            "duration": 600.0,
            "extractor_key": "Rumble",
            "formats": [
                {"format_id": "timeline-0", "format_note": "Timeline", "ext": "mp4", "height": 180},
                {"format_id": "thumb-1", "ext": "jpg", "height": 720},
                {"format_id": "audio-0", "vcodec": "none", "ext": "m4a", "height": 0},
                {"format_id": "mp4-360p", "ext": "mp4", "height": 360, "filesize": 12_000_000},
                {"format_id": "mp4-720p", "ext": "mp4", "height": 720, "filesize": 28_000_000},
                {"format_id": "mp4-1080p", "ext": "mp4", "height": 1080, "filesize": 55_000_000},
            ],
        }
        probe = uploader._probe_from_ytdlp_json("https://rumble.com/v123", rumble_json)
        self.assertEqual([q.height for q in probe.qualities], [1080, 720, 360])
        self.assertNotIn(180, [q.height for q in probe.qualities])
        self.assertTrue(all("[format_id!^=?timeline][format_note!=?Timeline]" in q.format_id for q in probe.qualities))

    def test_http_download_incomplete_raises_exact_error_and_retries_with_range(self) -> None:
        seen_ranges: list[str | None] = []

        class _FakeContent:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            async def iter_chunked(self, _size: int):
                if self._payload:
                    yield self._payload

        class _FakeResponse:
            def __init__(self, status: int, headers: dict[str, str], payload: bytes) -> None:
                self.status = status
                self.headers = headers
                self.content = _FakeContent(payload)

            async def __aenter__(self) -> _FakeResponse:
                return self

            async def __aexit__(self, *_args) -> None:
                return None

        class _FakeSession:
            def __init__(self, *a, **kw) -> None:
                pass

            async def __aenter__(self) -> _FakeSession:
                return self

            async def __aexit__(self, *_args) -> None:
                return None

            def get(self, _url: str, headers: dict[str, str] | None = None, **_kw) -> _FakeResponse:
                seen_ranges.append((headers or {}).get("Range"))
                return _FakeResponse(200, {"Content-Length": "10"}, b"abcd")

        orig_client_session = uploader.aiohttp.ClientSession
        orig_has_curl = uploader.has_curl_cffi
        uploader.aiohttp.ClientSession = _FakeSession
        uploader.has_curl_cffi = lambda: False
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                out_file = Path(tmpdir) / "incompleto.mp4"
                cancel_ev = asyncio.Event()
                with self.assertRaises(RuntimeError) as ctx:
                    asyncio.run(
                        uploader._stream_direct_http_or_curl(
                            "https://cdn.example/video.mp4",
                            out_file,
                            {},
                            cancel_ev,
                        )
                    )
                self.assertEqual(str(ctx.exception), "descarga incompleta: 4 de 10")
                self.assertEqual(len(seen_ranges), 4)
                self.assertIsNone(seen_ranges[0])
                self.assertEqual(seen_ranges[1:], ["bytes=4-", "bytes=4-", "bytes=4-"])
        finally:
            uploader.aiohttp.ClientSession = orig_client_session
            uploader.has_curl_cffi = orig_has_curl

    def test_fast_upload_threshold_50mib_fallback_and_min_two_workers(self) -> None:
        # 1) Umbral 50 MiB: un archivo de 12 MiB debe usar SaveFilePart (is_big == False)
        seen_requests: list[object] = []

        class _ClientOk:
            async def invoke(self, req, sleep_threshold: int = 30):
                seen_requests.append(req)
                return None

        pool_ok = fast_transfer.FastTransferPool(_ClientOk(), workers=1)
        self.assertGreaterEqual(pool_ok.workers, 2)

        with tempfile.TemporaryDirectory() as tmpdir:
            f_12m = Path(tmpdir) / "sample_12m.bin"
            f_12m.write_bytes(b"\x00" * (12 * 1024 * 1024))
            res_12m = asyncio.run(pool_ok.upload_file_fast(f_12m))
            self.assertIsInstance(res_12m, fast_transfer.InputFile)
            self.assertTrue(all(isinstance(r, fast_transfer.SaveFilePart) for r in seen_requests))

        # 2) Fallo en pool paralelo -> registra excepciones, cae a subida estándar y mantiene >= 2 workers
        fallback_calls: list[str] = []

        class _FailingClient:
            async def invoke(self, _req, sleep_threshold: int = 30):
                raise RuntimeError("fallo simulado en parte MTProto")

            async def save_file(self, path: str, progress=None):
                fallback_calls.append(path)
                return fast_transfer.InputFile(id=999, parts=1, name=Path(path).name, md5_checksum="")

        orig_sleep = fast_transfer.asyncio.sleep

        async def _no_sleep(_sec: float) -> None:
            return None

        fast_transfer.asyncio.sleep = _no_sleep
        try:
            pool_fail = fast_transfer.FastTransferPool(_FailingClient(), workers=4)
            with tempfile.TemporaryDirectory() as tmpdir:
                f_small = Path(tmpdir) / "fail_test.mp4"
                f_small.write_bytes(b"123456")
                with self.assertLogs("hydrocompress.fast_transfer", level=logging.WARNING) as logs:
                    res_fb = asyncio.run(pool_fail.upload_file_fast(f_small))
                self.assertEqual(len(fallback_calls), 1)
                self.assertGreaterEqual(pool_fail.workers, 2)
                self.assertEqual(res_fb.id, 999)
                joined_logs = "\n".join(logs.output)
                self.assertIn("RuntimeError", joined_logs)
                self.assertIn("fallo simulado en parte MTProto", joined_logs)
        finally:
            fast_transfer.asyncio.sleep = orig_sleep

    def test_ssrf_blocks_private_loopback_metadata_and_redirect(self) -> None:
        for bad in (
            "http://127.0.0.1/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.2/internal",
            "http://[::1]/admin",
            "http://localhost:8080/",
            "file:///etc/passwd",
        ):
            with self.assertRaises(ValueError):
                web_sniffer._validate_external_url(bad)

        # Redirección hacia metadata IP debe ser bloqueada por _stream_direct_http_or_curl
        class _RedirectResp:
            status = 302
            headers = {"Location": "http://169.254.169.254/latest/meta-data/"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

        class _RedirectSession:
            def __init__(self, *a, **kw) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

            def get(self, _u: str, **_kw):
                return _RedirectResp()

        orig_sess = uploader.aiohttp.ClientSession
        orig_curl = uploader.has_curl_cffi
        uploader.aiohttp.ClientSession = _RedirectSession
        uploader.has_curl_cffi = lambda: False
        try:
            with tempfile.TemporaryDirectory() as td:
                with self.assertRaises(ValueError):
                    asyncio.run(
                        uploader._stream_direct_http_or_curl(
                            "https://public.example.com/start.mp4",
                            Path(td) / "out.mp4",
                            {},
                            asyncio.Event(),
                        )
                    )
        finally:
            uploader.aiohttp.ClientSession = orig_sess
            uploader.has_curl_cffi = orig_curl

    def test_archive_tools_max_extract_gb_multipart_and_symlinks(self) -> None:
        import os
        import zipfile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1 = root / "pack.part1.rar"
            p2 = root / "pack.part2.rar"
            p1.write_bytes(b"rar1")
            p2.write_bytes(b"rar2")
            is_multi, first_part = archive_tools._detect_multipart_archive(p2)
            self.assertTrue(is_multi)
            self.assertEqual(first_part, p1)
            self.assertTrue(archive_tools.is_archive_file(root / "backup.z01"))

            # ZIP real que excede límite diminuto
            zpath = root / "big.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("video.bin", b"A" * 8192)
            with self.assertRaises(RuntimeError):
                asyncio.run(archive_tools.extract_archive(zpath, root / "out", root, max_extract_gb=0.000001))

            # Limpieza de symlinks
            ext_dir = root / "symtest"
            ext_dir.mkdir()
            real_f = ext_dir / "ok.txt"
            real_f.write_text("ok", encoding="utf-8")
            link_f = ext_dir / "evil_link"
            os.symlink("/etc/passwd", link_f)
            removed = archive_tools._cleanup_symlinks(ext_dir)
            self.assertEqual(removed, 1)
            self.assertFalse(link_f.exists() or link_f.is_symlink())
            self.assertTrue(real_f.is_file())

    def test_host_extractors_1fichier_and_bunkr(self) -> None:
        import base64
        import math

        self.assertEqual(host_extractors.identify_file_host("https://1fichier.com/?abcd1234"), "1fichier")
        self.assertEqual(host_extractors.identify_file_host("https://bunkr.si/f/test999"), "bunkr")

        # XOR de Bunkr
        ts = 1700000000
        key = f"SECRET_KEY_{math.floor(ts / 3600)}".encode("utf-8")
        plain = b"https://cdn.bunkr.ru/video_hd.mp4"
        xored = bytes(plain[i] ^ key[i % len(key)] for i in range(len(plain)))
        decoded = host_extractors._decode_bunkr_xor_url(base64.b64encode(xored).decode("ascii"), ts)
        self.assertEqual(decoded, "https://cdn.bunkr.ru/video_hd.mp4")

    def test_multi_audio_probe_and_progress_card_telemetry(self) -> None:
        multi_json = {
            "id": "mv1",
            "title": "Película Dual",
            "duration": 120.0,
            "extractor_key": "Generic",
            "formats": [
                {"format_id": "v1080", "vcodec": "vp9", "acodec": "none", "ext": "webm", "height": 1080},
                {"format_id": "a-es", "vcodec": "none", "acodec": "opus", "ext": "webm", "language": "es"},
                {"format_id": "a-en", "vcodec": "none", "acodec": "opus", "ext": "webm", "language": "en"},
            ],
        }
        res = uploader._probe_from_ytdlp_json("https://example.org/watch/1", multi_json)
        self.assertEqual([t.lang_code for t in res.audio_tracks], ["es", "en"])
        kb_multi = ui_helpers.build_url_quality_keyboard("j1", res.qualities, audio_tracks=res.audio_tracks)
        # Primera fila debe contener los 2 botones de idioma
        self.assertTrue(any("es" in getattr(btn, "callback_data", "") for btn in kb_multi.inline_keyboard[0]))

        # Si solo hay 1 idioma no se muestra fila de selector
        kb_single = ui_helpers.build_url_quality_keyboard("j2", res.qualities, audio_tracks=res.audio_tracks[:1])
        self.assertFalse(any("alang" in getattr(btn, "callback_data", "") for row in kb_single.inline_keyboard for btn in row))

        # Tarjeta normal vs tarjeta dueño
        telem = resource_monitor.OwnerTelemetry(
            cpu_pct=42.0,
            ram_used_bytes=2 * 1024**3,
            ram_total_bytes=8 * 1024**3,
            bot_ram_bytes=128 * 1024**2,
            disk_free_bytes=10 * 1024**3,
            disk_total_bytes=50 * 1024**3,
            active_threads=4,
        )
        card_user = ui_helpers.format_progress_card(
            title="Descargando", filename="video.mp4", percent=50.0, done_bytes=500, total_bytes=1000,
            speed_text="5.00 MB/s", eta_sec=30, resolution="1080p", job_id="abc",
        )
        card_owner = ui_helpers.format_progress_card(
            title="Descargando", filename="video.mp4", percent=50.0, done_bytes=500, total_bytes=1000,
            speed_text="5.00 MB/s", eta_sec=30, resolution="1080p", job_id="abc", owner_telemetry=telem,
        )
        self.assertIn("5.00 MB/s", card_user)
        self.assertIn("1080p", card_user)
        self.assertNotIn("Sistema:", card_user)
        self.assertIn("CPU `42.0%`", card_owner)
        self.assertIn("Hilos:", card_owner)

    def test_git_updater_nested_repo_sync_preserves_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            nested = repo / "bot_source" / "telegram-bot"
            (nested / "core").mkdir(parents=True)
            (nested / "handlers").mkdir(parents=True)
            (nested / "bot.py").write_text("# nuevo", encoding="utf-8")
            (nested / ".env").write_text("TOKEN=fake_in_repo", encoding="utf-8")

            app_dir = root / "running"
            app_dir.mkdir()
            (app_dir / "bot.py").write_text("# viejo", encoding="utf-8")
            (app_dir / ".env").write_text("TOKEN=real_secret", encoding="utf-8")

            found = git_updater._find_bot_source_root(repo, app_dir)
            self.assertEqual(found, nested.resolve())
            copied = git_updater._sync_source_tree_to_app_dir(found, app_dir)
            self.assertGreaterEqual(copied, 1)
            self.assertEqual((app_dir / "bot.py").read_text(encoding="utf-8"), "# nuevo")
            self.assertEqual((app_dir / ".env").read_text(encoding="utf-8"), "TOKEN=real_secret")

    def test_web_sniffer_ignores_year_2026_movie_links_and_youtube_trailers(self) -> None:
        movie_url = "https://compucalitv.tv/peliculas/el-corazon-de-la-bestia-2026"
        candidates = [
            ("https://compucalitv.tv/peliculas/otra-pelicula-recomendada-2026", "Otra Película (2026)"),
            ("https://compucalitv.tv/peliculas/estreno-accion-2025", "Estreno Acción 2025"),
        ]
        chapters = web_sniffer.detect_chapters_from_candidates(movie_url, "El corazón de la bestia", candidates)
        self.assertEqual(chapters, [])
        self.assertFalse(web_sniffer._is_video_embed_url("https://www.youtube.com/embed/xyz123", movie_url))
        self.assertTrue(web_sniffer._is_video_embed_url("https://vimeos.net/embed-abc123.html", movie_url))

    def test_series_extractor_skips_compucalitv_movies_and_recommended_sections(self) -> None:
        movie_url = "https://compucalitv.tv/peliculas/el-corazon-de-la-bestia-2026"
        self.assertFalse(series_extractor.is_likely_series_url(movie_url))
        self.assertTrue(series_extractor.is_likely_series_url("https://compucalitv.tv/series/breaking-bad"))
        self.assertIsNone(asyncio.run(series_extractor.extract_series_catalog(movie_url)))

        html_doc = """
        <html><body>
          <div class="episodes">
            <a href="/serie-episodio-1">Episodio 1</a>
            <a href="/serie-episodio-2">Episodio 2</a>
          </div>
          <section class="related">
            <h2>Te puede gustar</h2>
            <a href="/otra-serie-episodio-99">Recomendado 99</a>
          </section>
          <aside class="sidebar">
            <a href="/popular-episodio-50">Popular 50</a>
          </aside>
        </body></html>
        """
        parser = series_extractor._SeriesHTMLParser()
        parser.feed(html_doc)
        hrefs = [href for href, _, _ in parser.links]
        self.assertIn("/serie-episodio-1", hrefs)
        self.assertIn("/serie-episodio-2", hrefs)
        self.assertNotIn("/otra-serie-episodio-99", hrefs)
        self.assertNotIn("/popular-episodio-50", hrefs)

    def test_compucalitv_search_ranking_post_cache_and_probe(self) -> None:
        compucalitv.clear_compucalitv_cache()
        terms = compucalitv._build_search_terms("el corazon de la bestia 2026")
        self.assertTrue(terms)
        self.assertTrue(all(3 <= len(t) <= 15 for t in terms))

        async def _fake_api(path: str, params=None, session=None):
            params = params or {}
            if path == "/search":
                if params.get("post_type") == "movies":
                    return {
                        "error": False,
                        "data": {
                            "posts": [
                                {
                                    "_id": 88565,
                                    "title": "El corazón de la bestia",
                                    "original_title": "Heart of the Beast",
                                    "slug": "el-corazon-de-la-bestia-2026",
                                    "type": "movies",
                                    "release_date": "2026-04-01",
                                    "rating": "7.9",
                                    "runtime": 115,
                                },
                                {
                                    "_id": 77777,
                                    "title": "La bestia del pantano",
                                    "original_title": "Swamp Beast",
                                    "slug": "la-bestia-del-pantano-2022",
                                    "type": "movies",
                                    "release_date": "2022-05-10",
                                    "rating": "6.1",
                                    "runtime": 95,
                                },
                            ]
                        },
                    }
                return {"error": False, "data": {"posts": []}}
            if path == "/single":
                return {
                    "error": False,
                    "data": {
                        "_id": 88565,
                        "title": "El corazón de la bestia",
                        "original_title": "Heart of the Beast",
                        "slug": "el-corazon-de-la-bestia-2026",
                        "type": "movies",
                        "runtime": 115,
                        "rating": "7.9",
                    },
                }
            if path == "/player":
                return {
                    "error": False,
                    "data": [
                        {"url": "https://voe.sx/e/abc123", "quality": "720p"},
                        {"url": "https://vimeos.net/embed-xyz999.html", "quality": "1080p"},
                    ],
                }
            if path == "/downloads":
                return {
                    "error": False,
                    "data": [
                        {"url": "https://1fichier.com/?test4k", "quality": "4K HDR", "size": "12 GB"},
                        {"url": "https://pixeldrain.com/u/fast1080", "quality": "1080p", "size": "2.4 GB"},
                        {"url": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", "quality": "720p", "size": "1.2 GB"},
                    ],
                }
            return {"error": False, "data": []}

        orig_fetch = compucalitv._fetch_api_json
        orig_validate = compucalitv._validate_external_url
        orig_up_validate = uploader._validate_external_url
        compucalitv._fetch_api_json = _fake_api
        compucalitv._validate_external_url = lambda u: u
        uploader._validate_external_url = lambda u: u
        try:
            results = asyncio.run(compucalitv.search_compucalitv("el corazon de la bestia"))
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0].post_id, 88565)
            self.assertEqual(results[0].url, "https://compucalitv.tv/peliculas/el-corazon-de-la-bestia-2026")

            probe = asyncio.run(
                uploader.probe_url_info(
                    "https://compucalitv.tv/peliculas/el-corazon-de-la-bestia-2026",
                    Path("/tmp"),
                )
            )
            self.assertEqual(probe.title, "El corazón de la bestia")
            self.assertEqual(probe.extractor_key, "compucalitv")
            self.assertEqual(probe.media_id, "88565")
            self.assertEqual([q.height for q in probe.qualities], [2160, 1080, 720])
            self.assertTrue(probe.rescued_by_playwright)

            post = asyncio.run(compucalitv.fetch_compucalitv_post("https://compucalitv.tv/peliculas/el-corazon-de-la-bestia-2026"))
            assert post is not None
            embeds, hosts, magnets = compucalitv.rank_compucalitv_sources(post, max_height=1080)
            self.assertEqual(embeds[0], "https://vimeos.net/embed-xyz999.html")
            self.assertEqual(hosts[0], "https://pixeldrain.com/u/fast1080")
            self.assertEqual(len(magnets), 1)
        finally:
            compucalitv._fetch_api_json = orig_fetch
            compucalitv._validate_external_url = orig_validate
            uploader._validate_external_url = orig_up_validate
            compucalitv.clear_compucalitv_cache()

    def test_compucali_search_keyboard_pagination_and_filters(self) -> None:
        sample = [
            compucalitv.CompucaliSearchResult(
                post_id=i,
                title=f"Película {i}",
                original_title=f"Movie {i}",
                slug=f"pelicula-{i}",
                post_type="movies" if i % 2 == 0 else "tvshows",
                url=f"https://compucalitv.tv/peliculas/pelicula-{i}",
                year="2026",
            )
            for i in range(1, 9)
        ]
        kb_p0 = ui_helpers.build_compucali_search_keyboard("s1", sample, active_filter="all", page=0, per_page=6)
        flat_cbs_p0 = [getattr(b, "callback_data", "") for row in kb_p0.inline_keyboard for b in row]
        self.assertIn("ccv:pg:s1:1", flat_cbs_p0)
        self.assertIn("ccv:pick:s1:1", flat_cbs_p0)
        self.assertNotIn("ccv:pick:s1:7", flat_cbs_p0)

        kb_movies = ui_helpers.build_compucali_search_keyboard("s1", sample, active_filter="movies", page=0, per_page=6)
        flat_cbs_m = [getattr(b, "callback_data", "") for row in kb_movies.inline_keyboard for b in row]
        self.assertIn("ccv:pick:s1:2", flat_cbs_m)
        self.assertNotIn("ccv:pick:s1:1", flat_cbs_m)

    def test_animeyt_url_and_keyboard(self) -> None:
        from core import animeyt
        ayt_url = "https://animeyt.cc/47683/anime/kusuriya-no-hitorigoto-capitulo-1/"
        self.assertTrue(animeyt.is_animeyt_url(ayt_url))
        self.assertFalse(animeyt.is_animeyt_url("https://example.com/anime"))

        sample = [
            animeyt.AnimeYTSearchResult(
                post_id=str(i),
                title=f"Anime {i}",
                slug=f"anime-{i}",
                url=f"https://animeyt.cc/anime/anime-{i}",
            )
            for i in range(1, 9)
        ]
        kb = ui_helpers.build_animeyt_search_keyboard("ayt1", sample, page=0, per_page=6)
        flat = [getattr(b, "callback_data", "") for row in kb.inline_keyboard for b in row]
        self.assertIn("ayt:pg:ayt1:1", flat)
        self.assertIn("ayt:pick:ayt1:1", flat)


if __name__ == "__main__":
    unittest.main()
