from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()

from core import animeyt, uploader  # noqa: E402
from core.compucalitv import CompucaliDownloadSource, CompucaliPlayerSource, CompucaliPost  # noqa: E402
from core.host_extractors import ExtractedHostLink  # noqa: E402
from core.web_sniffer import WebSniffResult  # noqa: E402


SAMPLE_SEARCH_HTML = """
<main>
<article class="aniyt-anime-card">
    <a class="aniyt-anime-poster" href="https://animeyt.cc/pelicula/kimetsu-no-yaiba-movie-mugen-jou-hen/">
        <img src="https://i0.wp.com/animeyt.cc/poster1.jpg" alt="Kimetsu no Yaiba Movie 1: Mugenjou-hen &#8211; Akaza Sairai">
        <span class="aniyt-card-scan"></span><span class="aniyt-card-score">★ 8,9</span><span class="aniyt-anime-type">Película</span>
    </a>
    <div class="aniyt-anime-body">
        <h3><a href="https://animeyt.cc/pelicula/kimetsu-no-yaiba-movie-mugen-jou-hen/">Kimetsu no Yaiba Movie 1: Mugenjou-hen &#8211; Akaza Sairai</a></h3>
        <p>Finalizado · Verano 2025</p>
    </div>
</article>
<article class="aniyt-anime-card">
    <a class="aniyt-anime-poster" href="https://animeyt.cc/tv/kimetsu-no-yaiba-hashira-geiko-hen/">
        <img src="https://i0.wp.com/animeyt.cc/poster2.jpg" alt="Kimetsu no Yaiba: Hashira Geiko-hen">
        <span class="aniyt-card-scan"></span><span class="aniyt-card-score">★ 7,0</span>
    </a>
    <div class="aniyt-anime-body">
        <h3><a href="https://animeyt.cc/tv/kimetsu-no-yaiba-hashira-geiko-hen/">Kimetsu no Yaiba: Hashira Geiko-hen</a></h3>
        <p>Finalizado · Primavera 2024</p>
    </div>
</article>
</main>
"""

SAMPLE_MOVIE_LANDING_HTML = """
<html><head><title>Kimetsu no Yaiba Movie 1: Mugenjou-hen - Akaza Sairai (2025) Sub Español - AnimeYT</title></head>
<body><main>
<h1>Kimetsu no Yaiba Movie 1: Mugenjou-hen - Akaza Sairai (2025)</h1>
<iframe data-aniyt-trailer-frame src="https://www.youtube.com/embed/trailer123"></iframe>
<div class="aniyt-episode-grid">
  <article class="aniyt-episode-card" data-episode-id="112697" data-episode-search="Fortaleza Infinita">
    <a class="aniyt-episode-media" href="https://animeyt.cc/112697/anime/kimetsu-no-yaiba-movie-1-mugenjou-hen-akaza-sairai-2026/">
      <span class="aniyt-card-code">EP Movie | 4K</span>
    </a>
    <h3 class="aniyt-episode-card-title"><a href="https://animeyt.cc/112697/anime/kimetsu-no-yaiba-movie-1-mugenjou-hen-akaza-sairai-2026/">Fortaleza Infinita</a></h3>
  </article>
</div>
<aside><a href="https://animeyt.cc/tv/otro-anime-relacionado/">Otro Anime</a></aside>
</main></body></html>
"""

SAMPLE_WATCH_HTML = """
<html><head><title>Kimetsu no Yaiba Movie 1: Mugenjou-hen - Akaza Sairai (2025) Sub Español Pelicula Completa - AnimeYT</title></head>
<body><main>
<h1>Kimetsu no Yaiba Movie 1: Mugenjou-hen - Akaza Sairai (2025)</h1>
<iframe data-lazyloaded="1" src="about:blank" data-src="https://mytsumi.com/multiplayer/multi.php?server=multi
&amp;sub=sub111
&amp;lat=lat222
&amp;cast=cast333"></iframe>
<noscript><iframe src="https://mytsumi.com/multiplayer/multi.php?server=multi
&amp;sub=sub111
&amp;lat=lat222
&amp;cast=cast333"></iframe></noscript>
</main></body></html>
"""

SAMPLE_MULTI_HTML = """
<div class="buttons">
  <a href="https://mytsumi.com/multiplayer/contenedor.php?id=sub111"><button>Sub Español</button></a>
  <a href="https://mytsumi.com/multiplayer/contenedor.php?id=lat222"><button>Latino</button></a>
  <a href="https://mytsumi.com/multiplayer/contenedor.php?id=cast333"><button>Castellano</button></a>
</div>
"""

SAMPLE_CONTENEDOR_SUB = """
<script>
const videoTabs = [{"id":1,"tab_name":"OK","url":"https:\\/\\/ok.ru\\/videoembed\\/999111","status":"active","is_fake_player":false},{"id":2,"tab_name":"Moon","url":"https:\\/\\/bysesukior.com\\/e\\/abc123","status":"active","is_fake_player":false}];
const downloadsByQuality = {"720p":[{"download_url":"https:\\/\\/pixeldrain.com\\/u\\/sub720"}],"1080p":[{"download_url":"https:\\/\\/gofile.io\\/d\\/sub1080"}]};
</script>
"""

SAMPLE_CONTENEDOR_LAT = """
<script>
const videoTabs = [{"id":3,"tab_name":"OK","url":"https:\\/\\/ok.ru\\/videoembed\\/888222","status":"active","is_fake_player":false}];
const downloadsByQuality = {"1080p":[{"download_url":"https:\\/\\/pixeldrain.com\\/u\\/lat1080"}]};
</script>
"""

SAMPLE_SERIES_HTML = """
<html><head><title>Kimetsu no Yaiba: Hashira Geiko-hen (2024) Sub Español - AnimeYT</title></head>
<body><main>
<h1><span>Kimetsu no Yaiba: Hashira Geiko-hen</span></h1>
<div class="aniyt-episode-grid">
  <article class="aniyt-episode-card" data-episode-id="60172">
    <a class="aniyt-episode-media" href="https://animeyt.cc/60172/anime/kimetsu-no-yaiba-hashira-geiko-hen-capitulo-1-esp/"><span class="aniyt-card-code">EP 1</span></a>
    <h3><a href="https://animeyt.cc/60172/anime/kimetsu-no-yaiba-hashira-geiko-hen-capitulo-1-esp/">Episodio 1</a></h3>
  </article>
  <article class="aniyt-episode-card" data-episode-id="60859">
    <a class="aniyt-episode-media" href="https://animeyt.cc/60859/anime/kimetsu-no-yaiba-hashira-geiko-hen-capitulo-2-es/"><span class="aniyt-card-code">EP 2</span></a>
    <h3><a href="https://animeyt.cc/60859/anime/kimetsu-no-yaiba-hashira-geiko-hen-capitulo-2-es/">Episodio 2</a></h3>
  </article>
</div>
<aside><a href="https://animeyt.cc/tv/related-show/">Related Show</a></aside>
</main></body></html>
"""


class TestAnimeYTAndCompucaliTV(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        animeyt.clear_animeyt_cache()

    def test_search_parser_extracts_clean_titles_and_unique_ids(self) -> None:
        parser = animeyt._AnimeYTSearchHTMLParser()
        parser.feed(SAMPLE_SEARCH_HTML)
        parser.close()

        self.assertEqual(len(parser.results), 2)
        first, second = parser.results
        self.assertEqual(first.title, "Kimetsu no Yaiba Movie 1: Mugenjou-hen – Akaza Sairai")
        self.assertEqual(first.post_type, "pelicula")
        self.assertEqual(first.year, "2025")
        self.assertEqual(first.rating, "8,9")
        self.assertEqual(second.title, "Kimetsu no Yaiba: Hashira Geiko-hen")
        self.assertEqual(second.post_type, "tv")
        self.assertNotEqual(first.post_id, second.post_id)
        self.assertNotEqual(first.post_id, "0")

    async def test_fetch_animeyt_movie_resolves_to_watch_and_mytsumi_audio(self) -> None:
        async def fake_fetch(url: str, *, referer: str = "", timeout_sec: float = 18.0) -> str:
            if "/pelicula/" in url:
                return SAMPLE_MOVIE_LANDING_HTML
            if "/112697/anime/" in url:
                return SAMPLE_WATCH_HTML
            if "multi.php" in url:
                return SAMPLE_MULTI_HTML
            if "id=sub111" in url:
                return SAMPLE_CONTENEDOR_SUB
            if "id=lat222" in url:
                return SAMPLE_CONTENEDOR_LAT
            return ""

        with patch.object(animeyt, "_fetch_text_http", side_effect=fake_fetch):
            post = await animeyt.fetch_animeyt_post(
                "https://animeyt.cc/pelicula/kimetsu-no-yaiba-movie-mugen-jou-hen/"
            )

        assert post is not None
        self.assertEqual(
            post.url,
            "https://animeyt.cc/112697/anime/kimetsu-no-yaiba-movie-1-mugenjou-hen-akaza-sairai-2026/",
        )
        self.assertEqual([c for c, _ in post.audio_options], ["sub", "lat"])

        embeds_sub, dls_sub, _ = animeyt.rank_animeyt_sources(post, max_height=1080, audio_lang="sub")
        self.assertEqual(dls_sub[0], "https://gofile.io/d/sub1080")
        self.assertIn("https://pixeldrain.com/u/sub720", dls_sub)
        self.assertEqual(embeds_sub[0], "https://ok.ru/videoembed/999111")

        embeds_lat, dls_lat, _ = animeyt.rank_animeyt_sources(post, max_height=1080, audio_lang="lat")
        self.assertEqual(dls_lat[0], "https://pixeldrain.com/u/lat1080")
        self.assertEqual(embeds_lat[0], "https://ok.ru/videoembed/888222")

    async def test_fetch_animeyt_series_builds_catalog_without_sidebar_links(self) -> None:
        with patch.object(animeyt, "_fetch_text_http", AsyncMock(return_value=SAMPLE_SERIES_HTML)):
            post = await animeyt.fetch_animeyt_post(
                "https://animeyt.cc/tv/kimetsu-no-yaiba-hashira-geiko-hen/"
            )

        assert post is not None
        self.assertEqual(len(post.episodes), 2)
        self.assertEqual([ep.episode_number for ep in post.episodes], [1, 2])
        cat = animeyt.build_animeyt_series_catalog(post)
        assert cat is not None
        self.assertEqual(cat.series_title, "Kimetsu no Yaiba: Hashira Geiko-hen")
        self.assertEqual(len(cat.seasons[0].episodes), 2)

    async def test_probe_animeyt_empty_post_does_not_fabricate_fake_quality(self) -> None:
        empty_post = animeyt.AnimeYTPost(
            post_id="999",
            title="Empty Anime",
            slug="empty-anime",
            url="https://animeyt.cc/999/anime/empty-anime/",
        )
        with patch.object(uploader, "fetch_animeyt_post", AsyncMock(return_value=empty_post)):
            res = await uploader.probe_url_info(empty_post.url, Path("/tmp/bin"))

        self.assertEqual(res.qualities, [])
        self.assertFalse(res.rescued_by_playwright)

    async def test_download_animeyt_tries_host_then_chromium_page_fallback_with_clean_name(self) -> None:
        post = animeyt.AnimeYTPost(
            post_id="112697",
            title="Kimetsu no Yaiba: Castillo Infinito (2025)",
            slug="kimetsu",
            url="https://animeyt.cc/112697/anime/kimetsu/",
            player_sources=[],
            downloads=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            sniff_res = WebSniffResult(
                page_url=post.url,
                title=post.title,
                media_urls=["https://cdn.example.com/random_stream_8a9b.m3u8"],
                headers={"Referer": post.url},
            )

            async def fake_ff(stream_url, out_path, headers, cancel_event):
                out_path.write_bytes(b"mp4bytes")
                return out_path

            with (
                patch.object(uploader, "fetch_animeyt_post", AsyncMock(return_value=post)),
                patch.object(uploader, "ensure_ytdlp", return_value=None),
                patch.object(uploader, "sniff_web_media", AsyncMock(return_value=sniff_res)),
                patch.object(uploader, "_ffmpeg_stream_copy_download", side_effect=fake_ff),
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            ):
                out_file = await uploader.download_from_url(
                    post.url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                )

            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.name, "Kimetsu no Yaiba - Castillo Infinito (2025).mp4")

    async def test_compucalitv_preserves_curated_title_over_obfuscated_host_or_embed_name(self) -> None:
        ccv_post = CompucaliPost(
            post_id=77,
            title="Deadpool & Wolverine (2024)",
            original_title="Deadpool & Wolverine",
            slug="deadpool-wolverine-2024",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/deadpool-wolverine-2024",
            downloads=[
                CompucaliDownloadSource(
                    url="https://pixeldrain.com/u/abc123",
                    quality="1080p",
                    provider="pixeldrain",
                    height=1080,
                )
            ],
            player_sources=[
                CompucaliPlayerSource(url="https://vimeos.net/embed-xyz.html", height=720)
            ],
        )

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)

            async def fake_stream_dl(direct_u, out_p, hdrs, cancel_ev, size_b, on_prog):
                out_p.write_bytes(b"mkvdata")
                return out_p

            resolved_host = ExtractedHostLink(
                host="pixeldrain",
                direct_url="https://pixeldrain.com/api/file/abc123?download",
                filename="C0mpU_8492_x265_LAT.mkv",
                size_bytes=1024,
            )

            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=ccv_post)),
                patch.object(uploader, "ensure_ytdlp", return_value=None),
                patch.object(uploader, "resolve_host_link", AsyncMock(return_value=resolved_host)),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=fake_stream_dl),
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            ):
                out_file = await uploader.download_from_url(
                    ccv_post.url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                    max_height=2160,
                    filename_hint="",
                )

            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.name, "Deadpool _ Wolverine (2024).mkv")

    async def test_compucalitv_embed_renames_obfuscated_ytdlp_file_to_post_title(self) -> None:
        ccv_post = CompucaliPost(
            post_id=88,
            title="Dune: Part Two (2024)",
            original_title="Dune: Part Two",
            slug="dune-part-two-2024",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/dune-part-two-2024",
            player_sources=[
                CompucaliPlayerSource(url="https://vimeos.net/embed-xyz.html", height=1080)
            ],
        )

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)

            async def fake_ytdlp_dl(ytdlp, u, out_d, *a, **kw):
                f = out_d / "embed_video_98374 [vimeos].mp4"
                f.write_bytes(b"mp4data")
                return 0, f, ""

            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=ccv_post)),
                patch.object(uploader, "ensure_ytdlp", return_value=Path("/usr/bin/yt-dlp")),
                patch.object(uploader, "_run_ytdlp_download", side_effect=fake_ytdlp_dl),
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            ):
                out_file = await uploader.download_from_url(
                    ccv_post.url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                    max_height=1080,
                    filename_hint="Dune - Part Two (2024).mp4",
                )

            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.name, "Dune - Part Two (2024).mp4")


if __name__ == "__main__":
    unittest.main()
