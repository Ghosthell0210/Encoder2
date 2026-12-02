"""Tests del selector de formatos yt-dlp para filtros de timeline sin format_note/vcodec."""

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
    """Provee stubs mínimos si no están instaladas dependencias externas no usadas aquí."""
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

try:
    from yt_dlp import YoutubeDL  # noqa: E402
except ImportError:
    YoutubeDL = None  # type: ignore[assignment]

from core import uploader  # noqa: E402


async def _capture_ytdlp_format_arg(url: str, max_height: int | None = None) -> str:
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

    with (
        mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
        mock.patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_exec),
        tempfile.TemporaryDirectory() as td,
    ):
        await uploader._run_ytdlp_download(
            "yt-dlp",
            url,
            Path(td),
            asyncio.Event(),
            max_height,
            {},
        )

    idx = captured_cmd.index("-f")
    return captured_cmd[idx + 1]


def _select_format_ids(ydl: YoutubeDL, fmt_spec: str, info_dict: dict) -> list[str]:
    info_copy = {**info_dict, "formats": [dict(f) for f in info_dict["formats"]]}
    ydl.sort_formats(info_copy)
    selector = ydl.build_format_selector(fmt_spec)
    selected = list(selector({"formats": info_copy["formats"], "incomplete_formats": False}))
    return [f["format_id"] for f in selected]


@unittest.skipUnless(YoutubeDL is not None, "yt_dlp no está instalado")
class TestFormatSelector(unittest.TestCase):
    def test_rumble_without_format_note_or_vcodec_picks_1080_and_skips_timeline(self) -> None:
        ydl = YoutubeDL({"quiet": True})
        rumble_info = {
            "id": "v75s1xa",
            "title": "Alquimia Suprema",
            "duration": 900.0,
            "extractor_key": "Rumble",
            "formats": [
                {
                    "format_id": "timeline-0",
                    "format_note": "Timeline",
                    "acodec": "none",
                    "ext": "mp4",
                    "width": 320,
                    "height": 180,
                    "url": "https://rumble.com/timeline.mp4",
                },
                {
                    "format_id": "mp4-360p",
                    "ext": "mp4",
                    "width": 640,
                    "height": 360,
                    "url": "https://rumble.com/360p.mp4",
                },
                {
                    "format_id": "mp4-720p",
                    "ext": "mp4",
                    "width": 1280,
                    "height": 720,
                    "url": "https://rumble.com/720p.mp4",
                },
                {
                    "format_id": "mp4-1080p",
                    "ext": "mp4",
                    "width": 1920,
                    "height": 1080,
                    "url": "https://rumble.com/1080p.mp4",
                },
            ],
        }

        probe = uploader._probe_from_ytdlp_json("https://rumble.com/embed/v75s1xa/", rumble_info)
        self.assertEqual([q.height for q in probe.qualities], [1080, 720, 360])
        probe_1080_selector = probe.qualities[0].format_id
        download_selector = asyncio.run(_capture_ytdlp_format_arg("https://rumble.com/embed/v75s1xa/", max_height=1080))

        self.assertEqual(_select_format_ids(ydl, probe_1080_selector, rumble_info), ["mp4-1080p"])
        self.assertEqual(_select_format_ids(ydl, download_selector, rumble_info), ["mp4-1080p"])

        # El filtro anterior sin '?' rechazaba todos los formatos sin format_note
        old_selector = (
            "bv*[format_id!^=timeline][format_note!=Timeline][height<=1080]+ba/"
            "b[format_id!^=timeline][format_note!=Timeline][height<=1080]/"
            "best[format_id!^=timeline][format_note!=Timeline]"
        )
        self.assertEqual(_select_format_ids(ydl, old_selector, rumble_info), [])

    def test_direct_link_without_format_note_is_selected(self) -> None:
        ydl = YoutubeDL({"quiet": True})
        direct_info = {
            "id": "direct-mp4",
            "title": "Enlace directo",
            "extractor_key": "generic",
            "formats": [
                {
                    "format_id": "0",
                    "ext": "mp4",
                    "width": 1280,
                    "height": 720,
                    "url": "https://cdn.example.com/episodio.mp4",
                }
            ],
        }

        download_selector = asyncio.run(_capture_ytdlp_format_arg("https://cdn.example.com/episodio.mp4", max_height=None))
        self.assertEqual(_select_format_ids(ydl, download_selector, direct_info), ["0"])

        old_selector = (
            "bv*[format_id!^=timeline][format_note!=Timeline]+ba/"
            "b[format_id!^=timeline][format_note!=Timeline]/"
            "best[format_id!^=timeline][format_note!=Timeline]"
        )
        self.assertEqual(_select_format_ids(ydl, old_selector, direct_info), [])


if __name__ == "__main__":
    unittest.main()
