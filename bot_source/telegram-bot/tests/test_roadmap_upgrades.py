"""Pruebas unitarias e integración para las 4 mejoras estructurales del roadmap."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from tests.test_regression import _ensure_external_stubs

_ensure_external_stubs()


class _SqliteAsyncConn:
    """Adaptador async ligero sobre sqlite3 estándar para entornos de test sin aiosqlite."""

    def __init__(self, db_path: str) -> None:
        self._raw = sqlite3.connect(db_path)
        self._raw.row_factory = sqlite3.Row

    async def executescript(self, sql: str) -> None:
        self._raw.executescript(sql)

    def execute(self, sql: str, params=()):
        raw = self._raw

        class _Ctx:
            def __init__(self) -> None:
                self._cur = raw.execute(sql, params)

            @property
            def rowcount(self) -> int:
                return self._cur.rowcount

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

        return _Ctx()

    async def commit(self) -> None:
        self._raw.commit()

    async def close(self) -> None:
        self._raw.close()


async def _connect_sqlite(db_path: str) -> _SqliteAsyncConn:
    return _SqliteAsyncConn(db_path)

from config import BotConfig
from core.animeyt import AnimeYTSearchResult
from core.compucalitv import CompucaliSearchResult
from core.database import Database, make_canonical_item_key
from core.ffmpeg_engine import CompressionOptions
from core.host_extractors import (
    _HOST_HEALTH,
    get_host_health_snapshot,
    is_host_cooling_down,
    record_host_result,
    sort_urls_by_host_health,
)
from core.live_monitor import LiveChannelMonitor, is_series_watch_url
from core.queue_manager import (
    CompressionJob,
    QueueManager,
    _build_delivery_caption,
    _download_poster_thumb,
)
from core.series_extractor import SeasonInfo, SeriesCatalog, SeriesEpisode
from core.ui_helpers import (
    build_channels_keyboard,
    build_series_seasons_keyboard,
    build_unified_search_keyboard,
)
from core.unified_search import search_unified
from core.uploader import DirectLinkStore
from core.user_session import UserSessionManager
from sites.animeyt import AnimeYTHandler
from sites.compucalitv import CompucaliTVHandler


def _make_test_config(tmp_dir: Path) -> BotConfig:
    work = tmp_dir / "work"
    links = tmp_dir / "links"
    ws = tmp_dir / "ws"
    bins = tmp_dir / "bin"
    for p in (tmp_dir, work, links, ws, bins):
        p.mkdir(parents=True, exist_ok=True)
    return BotConfig(
        api_id=123456,
        api_hash="hash_test",
        bot_token="123:token",
        owner_id=999999,
        default_access_mode="private",
        max_concurrent_jobs=1,
        max_cpu_threads=2,
        large_file_uploader="split",
        data_dir=tmp_dir,
        work_dir=work,
        links_dir=links,
        workspace_dir=ws,
        bin_dir=bins,
        db_path=tmp_dir / "bot.db",
    )


class TestUnifiedSearchAndSites(unittest.IsolatedAsyncioTestCase):
    async def test_site_handlers_metadata(self) -> None:
        ccv = CompucaliTVHandler()
        ayt = AnimeYTHandler()
        self.assertTrue(ccv.matches("https://compucalitv.tv/movies/pelicula-1/"))
        self.assertFalse(ccv.matches("https://animeyt.cc/anime/naruto"))
        self.assertTrue(ccv.supports_search)
        self.assertFalse(ccv.handles_download)

        self.assertTrue(ayt.matches("https://animeyt.cc/anime/solo-leveling"))
        self.assertFalse(ayt.matches("https://compucalitv.tv/movies/foo/"))
        self.assertTrue(ayt.supports_search)
        self.assertFalse(ayt.handles_download)

    async def test_unified_search_merges_and_filters(self) -> None:
        ccv_mock = [
            CompucaliSearchResult(
                post_id=101,
                title="Solo Leveling La Pelicula",
                original_title="Solo Leveling",
                slug="solo-leveling",
                post_type="movies",
                url="https://compucalitv.tv/movies/solo-leveling/",
                year="2025",
                rating="8.7",
                poster_url="https://img.example/ccv.jpg",
            )
        ]
        ayt_mock = [
            AnimeYTSearchResult(
                post_id="solo-leveling",
                slug="solo-leveling",
                title="Solo Leveling Season 2",
                url="https://animeyt.cc/anime/solo-leveling-s2",
                post_type="tv",
                year="2025",
                poster_url="https://img.example/ayt.jpg",
            )
        ]
        with (
            patch("core.unified_search.search_compucalitv", AsyncMock(return_value=ccv_mock)),
            patch("core.unified_search.search_animeyt", AsyncMock(return_value=ayt_mock)),
        ):
            items = await search_unified("Solo Leveling", source="all", limit=10)

        self.assertEqual(len(items), 2)
        sources = {it.source_site for it in items}
        self.assertEqual(sources, {"compucalitv", "animeyt"})

        kb_all = build_unified_search_keyboard("s1", items, active_source="all")
        flat_cbs = [btn.callback_data for row in kb_all.inline_keyboard for btn in row]
        self.assertIn("uni:flt:s1:compucalitv", flat_cbs)
        self.assertIn("uni:flt:s1:animeyt", flat_cbs)
        self.assertIn("uni:pick:s1:c_101", flat_cbs)
        self.assertIn("uni:pick:s1:a_solo-leveling", flat_cbs)

        kb_ayt = build_unified_search_keyboard("s1", items, active_source="animeyt")
        pick_cbs = [
            btn.callback_data
            for row in kb_ayt.inline_keyboard
            for btn in row
            if (btn.callback_data or "").startswith("uni:pick:")
        ]
        self.assertEqual(pick_cbs, ["uni:pick:s1:a_solo-leveling"])


class TestHostHealthCooldown(unittest.TestCase):
    def setUp(self) -> None:
        _HOST_HEALTH.clear()

    def tearDown(self) -> None:
        _HOST_HEALTH.clear()

    def test_cooldown_sorts_unhealthy_hosts_last(self) -> None:
        url_bad = "https://1fichier.com/?abc123"
        url_good = "https://pixeldrain.com/u/good1"

        record_host_result("1fichier", False, "timeout")
        record_host_result("1fichier", False, "timeout")
        self.assertFalse(is_host_cooling_down("1fichier")[0])

        record_host_result("1fichier", False, "429")
        self.assertTrue(is_host_cooling_down("1fichier")[0])

        ordered = sort_urls_by_host_health([url_bad, url_good])
        self.assertEqual(ordered[0], url_good)
        self.assertEqual(ordered[1], url_bad)

        snap = get_host_health_snapshot()
        self.assertIn("1fichier", snap)
        self.assertGreater(snap["1fichier"]["cooldown_remaining_sec"], 0.0)

        record_host_result("1fichier", True)
        self.assertFalse(is_host_cooling_down("1fichier")[0])


class TestPersistentQueueAndDB(unittest.IsolatedAsyncioTestCase):
    async def test_queue_persistence_survives_restart_and_cancel_removes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_test_config(Path(td))
            fake_aiosql = types.SimpleNamespace(
                connect=_connect_sqlite,
                Row=sqlite3.Row,
                Connection=_SqliteAsyncConn,
            )
            with patch("core.database.aiosqlite", fake_aiosql):
                db = Database(cfg.db_path)
                await db.init(
                    owner_id=cfg.owner_id,
                    default_access_mode=cfg.default_access_mode,
                    default_concurrent_jobs=cfg.max_concurrent_jobs,
                    default_max_threads=cfg.max_cpu_threads,
                    default_uploader=cfg.large_file_uploader,
                )
                store = DirectLinkStore(cfg)
                sess = UserSessionManager(cfg)
                dummy_client = types.SimpleNamespace(
                    send_message=AsyncMock(return_value=types.SimpleNamespace(id=10))
                )

                qm1 = QueueManager(dummy_client, cfg, db, store, sess)
                job = CompressionJob(
                    job_id="job001",
                    user_id=cfg.owner_id,
                    user_label="@owner",
                    chat_id=cfg.owner_id,
                    status_message=None,
                    filename="SoloLeveling_S01E01.mp4",
                    preserve_filename=True,
                    options=CompressionOptions(),
                    source_url="https://example.com/ep1.mp4",
                    action_kind="leech",
                    poster_url="https://img.example/poster.jpg",
                    media_meta={"title": "Solo Leveling", "season": 1, "episode": 1},
                )
                await qm1.enqueue(job)

                saved = await db.list_queued_jobs()
                self.assertEqual(len(saved), 1)
                self.assertEqual(saved[0]["job_id"], "job001")
                self.assertEqual(saved[0]["_db_status"], "pending")

                # El apagado ordenado conserva los trabajos pendientes en SQLite
                await qm1.stop()
                saved_after_stop = await db.list_queued_jobs()
                self.assertEqual(len(saved_after_stop), 1)

                # Una nueva instancia de QueueManager restaura los trabajos pendientes
                qm2 = QueueManager(dummy_client, cfg, db, store, sess)
                restored = await qm2.restore_pending_jobs(notify_owner=False)
                self.assertEqual(restored, 1)
                _, pending = qm2.get_queue_snapshot()
                self.assertEqual([j.job_id for j in pending], ["job001"])
                self.assertEqual(pending[0].poster_url, "https://img.example/poster.jpg")
                self.assertEqual(pending[0].media_meta.get("episode"), 1)

                # Cancelar explícitamente sí borra el registro de SQLite
                qm2.cancel_job("job001")
                await asyncio.sleep(0.05)
                self.assertEqual(await db.list_queued_jobs(), [])
                await qm2.stop()
                await db.close()


class TestSeriesMonitorAndRichCaptions(unittest.IsolatedAsyncioTestCase):
    async def test_series_watch_initializes_baseline_then_enqueues_new_episode(self) -> None:
        self.assertTrue(is_series_watch_url("https://animeyt.cc/anime/frieren"))
        self.assertFalse(is_series_watch_url("https://twitch.tv/streamer"))

        with tempfile.TemporaryDirectory() as td:
            cfg = _make_test_config(Path(td))
            fake_aiosql = types.SimpleNamespace(
                connect=_connect_sqlite,
                Row=sqlite3.Row,
                Connection=_SqliteAsyncConn,
            )
            with patch("core.database.aiosqlite", fake_aiosql):
                db = Database(cfg.db_path)
                await db.init(
                    owner_id=cfg.owner_id,
                    default_access_mode=cfg.default_access_mode,
                    default_concurrent_jobs=cfg.max_concurrent_jobs,
                    default_max_threads=cfg.max_cpu_threads,
                    default_uploader=cfg.large_file_uploader,
                )
                rec = await db.add_watched_channel(
                    user_id=cfg.owner_id,
                    chat_id=cfg.owner_id,
                    channel_url="https://animeyt.cc/anime/frieren",
                    channel_name="Frieren",
                    post_action="compress",
                    max_height=1080,
                    watch_kind="series",
                    audio_lang="lat",
                )
                self.assertEqual(rec.watch_kind, "series")
                self.assertEqual(rec.audio_lang, "lat")

                channels_kb = build_channels_keyboard([rec])
                first_btn_text = channels_kb.inline_keyboard[0][0].text
                self.assertIn("📺", first_btn_text)

                dummy_client = types.SimpleNamespace(
                    send_message=AsyncMock(return_value=types.SimpleNamespace(id=55))
                )
                fake_queue = types.SimpleNamespace(
                    enqueued=[],
                    has_active_dedup_key=lambda k: any(j.dedup_key == k for j in fake_queue.enqueued),
                    enqueue=AsyncMock(side_effect=lambda j: (fake_queue.enqueued.append(j) or len(fake_queue.enqueued))),
                )
                monitor = LiveChannelMonitor(dummy_client, cfg, db, fake_queue)

                ep1 = SeriesEpisode(
                    series_title="Frieren",
                    season=1,
                    episode=1,
                    episode_label="E01",
                    title="Episodio 1",
                    url="https://animeyt.cc/ver/frieren-1",
                )
                ep2 = SeriesEpisode(
                    series_title="Frieren",
                    season=1,
                    episode=2,
                    episode_label="E02",
                    title="Episodio 2",
                    url="https://animeyt.cc/ver/frieren-2",
                )
                cat_initial = SeriesCatalog(
                    series_title="Frieren",
                    series_url="https://animeyt.cc/anime/frieren",
                    seasons=[SeasonInfo(season_number=1, label="Temporada 1", episodes=[ep1])],
                )
                cat_updated = SeriesCatalog(
                    series_title="Frieren",
                    series_url="https://animeyt.cc/anime/frieren",
                    seasons=[SeasonInfo(season_number=1, label="Temporada 1", episodes=[ep1, ep2])],
                )

                # Primera pasada: fija la línea base en T01E01 sin inundar
                with patch.object(
                    monitor,
                    "_fetch_series_catalog_for_watch",
                    AsyncMock(return_value=(cat_initial, "https://img.example/frieren.jpg", "Una maga elfa viaja...")),
                ):
                    started1, msg1 = await monitor.check_channel_now(rec.id)
                self.assertFalse(started1)
                self.assertIn("T01E01", msg1)
                self.assertEqual(len(fake_queue.enqueued), 0)

                # Segunda pasada: aparece ep2 -> encola solo ep2 con poster y metadatos
                with patch.object(
                    monitor,
                    "_fetch_series_catalog_for_watch",
                    AsyncMock(return_value=(cat_updated, "https://img.example/frieren.jpg", "Una maga elfa viaja...")),
                ):
                    started2, msg2 = await monitor.check_channel_now(rec.id)
                self.assertTrue(started2)
                self.assertIn("T01E02", msg2)
                self.assertEqual(len(fake_queue.enqueued), 1)

                queued_job = fake_queue.enqueued[0]
                self.assertEqual(queued_job.source_url, "https://animeyt.cc/ver/frieren-2")
                self.assertEqual(queued_job.poster_url, "https://img.example/frieren.jpg")
                self.assertEqual(queued_job.media_meta.get("episode"), 2)
                self.assertEqual(queued_job.download_audio_lang, "lat")

                # Tercera pasada con el mismo catálogo: no duplica
                with patch.object(
                    monitor,
                    "_fetch_series_catalog_for_watch",
                    AsyncMock(return_value=(cat_updated, "https://img.example/frieren.jpg", "Una maga elfa viaja...")),
                ):
                    started3, _ = await monitor.check_channel_now(rec.id)
                self.assertFalse(started3)
                self.assertEqual(len(fake_queue.enqueued), 1)

                # Verificar teclado de serie incluye botón de seguir estrenos
                ser_kb = build_series_seasons_keyboard("sj1", cat_updated)
                ser_cbs = [b.callback_data for r in ser_kb.inline_keyboard for b in r]
                self.assertIn("ser:watch:sj1", ser_cbs)
                await db.close()

    async def test_rich_caption_and_poster_thumb_guard(self) -> None:
        job = CompressionJob(
            job_id="cap1",
            user_id=1,
            user_label="@u",
            chat_id=1,
            status_message=None,
            filename="Frieren_T01E02.mp4",
            options=CompressionOptions(),
            download_audio_lang="lat",
            media_meta={
                "title": "Frieren",
                "season": 1,
                "episode": 2,
                "year": "2024",
                "rating": "9.1",
                "overview": "Historia épica de fantasía.",
            },
        )
        cap = _build_delivery_caption(
            job,
            action_label="Compresión H.265 CRF 26",
            res_lbl="1280x720",
            in_size=800 * 1024 * 1024,
            out_size=320 * 1024 * 1024,
            elapsed=95.0,
            output_path=Path("Frieren_T01E02.mp4"),
        )
        self.assertIn("Frieren (2024) · S01E02", cap)
        self.assertIn("Latino", cap)
        self.assertIn("9.1", cap)
        self.assertIn("-60.0%", cap)
        self.assertIn("Historia épica de fantasía.", cap)
        self.assertLessEqual(len(cap), 1020)

        with tempfile.TemporaryDirectory() as td:
            res = await _download_poster_thumb("file:///etc/passwd", Path(td) / "t.jpg")
            self.assertIsNone(res)


if __name__ == "__main__":
    unittest.main()
