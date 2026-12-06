"""Auditor de módulos y plugins para HydroCompress Bot."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import psutil

from config import BotConfig
from core.archive_tools import resolve_workspace_path
from core.database import Database
from core.ffmpeg_bootstrap import (
    _detect_7zz,
    _detect_ytdlp,
    build_disk_safe_env,
    find_missing_shared_libs,
    has_curl_cffi,
    has_libtorrent,
    has_mega_crypto,
    has_tgcrypto,
    verify_playwright_readiness,
)
from core.ffmpeg_engine import is_encoder_available
from core.host_extractors import get_host_health_snapshot, identify_file_host
from core.series_extractor import SeriesEpisode, parse_series_season_episode
from core.torrent_downloader import is_magnet_link
from core.ui_helpers import DIVIDER, safe_code
from core.web_sniffer import (
    detect_chapters_from_candidates,
    parse_episode_range,
    parse_hls_master_text,
)

if TYPE_CHECKING:
    from hydrogram import Client
    from core.live_monitor import LiveChannelMonitor
    from core.queue_manager import QueueManager
    from core.self_healer import SelfHealingSupervisor
    from core.uploader import DirectLinkStore
    from core.user_session import UserSessionManager

CheckStatus = Literal["ok", "warn", "fail"]


@dataclass(slots=True)
class ModuleCheckResult:
    name: str
    category: str
    status: CheckStatus
    detail: str
    latency_ms: float = 0.0


@dataclass(slots=True)
class AuditReport:
    checked_at: float
    trigger: str
    results: list[ModuleCheckResult] = field(default_factory=list)
    total_ms: float = 0.0

    @property
    def ok_count(self) -> int:
        return sum(1 for r in self.results if r.status == "ok")

    @property
    def warn_count(self) -> int:
        return sum(1 for r in self.results if r.status == "warn")

    @property
    def fail_count(self) -> int:
        return sum(1 for r in self.results if r.status == "fail")

    @property
    def overall_ok(self) -> bool:
        return self.fail_count == 0

    @property
    def has_issues(self) -> bool:
        return self.fail_count > 0 or self.warn_count > 0


def discover_bot_python_files(base_dir: Path) -> list[Path]:
    """Descubre todos los archivos .py propios del bot (raíz, core/, handlers/)."""
    files: list[Path] = []
    for root_name in ("bot.py", "config.py", "supervisor.py", "login_account.py"):
        candidate = base_dir / root_name
        if candidate.is_file():
            files.append(candidate)
    for sub in ("core", "handlers", "sites"):
        sub_dir = base_dir / sub
        if sub_dir.is_dir():
            for item in sorted(sub_dir.rglob("*.py")):
                if item.is_file():
                    files.append(item)
    return files


def compile_check_bot_files(base_dir: Path) -> tuple[bool, list[str]]:
    """Compila en memoria todos los archivos Python del bot sin dejar basura."""
    errors: list[str] = []
    for py_path in discover_bot_python_files(base_dir):
        try:
            source = py_path.read_text(encoding="utf-8")
            compile(source, str(py_path), "exec")
        except SyntaxError as exc:
            rel = py_path.relative_to(base_dir)
            errors.append(f"{rel}:{exc.lineno}: {exc.msg}")
        except Exception as exc:
            rel = py_path.relative_to(base_dir)
            errors.append(f"{rel}: {exc}")
    return len(errors) == 0, errors


async def pre_restart_validate(base_dir: Path) -> tuple[bool, list[str]]:
    """Valida sintaxis e importación limpia en subproceso antes de reiniciar tras /update."""
    ok_syntax, syntax_errors = await asyncio.to_thread(compile_check_bot_files, base_dir)
    if not ok_syntax:
        return False, syntax_errors

    probe_script = (
        "import importlib, sys\n"
        f"sys.path.insert(0, {str(base_dir)!r})\n"
        "modules = [\n"
        "  'config', 'core.database', 'core.ffmpeg_bootstrap', 'core.ffmpeg_engine',\n"
        "  'core.media_probe', 'core.media_tools', 'core.archive_tools',\n"
        "  'core.host_extractors', 'core.torrent_downloader', 'core.web_sniffer',\n"
        "  'core.unified_search', 'sites.registry', 'sites.compucalitv', 'sites.animeyt',\n"
        "  'core.uploader', 'core.queue_manager', 'core.live_monitor',\n"
        "  'core.ui_helpers', 'core.user_session', 'core.module_auditor',\n"
        "  'core.self_healer', 'handlers.user_handlers', 'handlers.admin_handlers',\n"
        "  'supervisor', 'bot'\n"
        "]\n"
        "errs = []\n"
        "for m in modules:\n"
        "  try:\n"
        "    importlib.import_module(m)\n"
        "  except Exception as e:\n"
        "    errs.append(f'{m}: {type(e).__name__}: {e}')\n"
        "if errs:\n"
        "  print('\\n'.join(errs))\n"
        "  sys.exit(1)\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        probe_script,
        cwd=str(base_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=35)
    if proc.returncode == 0:
        return True, []

    combined = (out.decode("utf-8", errors="replace") + "\n" + err.decode("utf-8", errors="replace")).strip()
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    return False, (lines[-8:] if lines else ["Error desconocido validando módulos actualizados."])


def collect_antiflood_snapshot(config: BotConfig, queue_mgr: Any | None = None) -> dict[str, Any]:
    """Lee límites efectivos de red/velocidad y descriptores locales del proceso sin enviar tráfico."""
    tcp_count = 0
    udp_count = 0
    thread_count = 0
    try:
        proc = psutil.Process()
        thread_count = int(proc.num_threads())
        conns = proc.net_connections(kind="inet") if hasattr(proc, "net_connections") else proc.connections(kind="inet")
        for c in conns:
            sock_type = getattr(c, "type", None)
            name = getattr(sock_type, "name", "")
            if "DGRAM" in name or sock_type == 2:
                udp_count += 1
            else:
                tcp_count += 1
    except Exception:
        pass

    dht_on = os.getenv("TORRENT_ENABLE_DHT", "").strip().lower() in {"1", "true", "yes"}
    return {
        "max_concurrent_jobs": int(getattr(queue_mgr, "concurrency_limit", getattr(config, "max_concurrent_jobs", 1))),
        "mtproto_sockets": int(getattr(config, "fast_transfer_sockets", 4)),
        "mtproto_workers": int(getattr(config, "fast_transfer_workers", 10)),
        "tgcrypto_active": bool(has_tgcrypto()),
        "http_workers": 6,
        "ytdlp_fragments": 8,
        "torrent_dht": dht_on,
        "torrent_utp": False,
        "torrent_max_peers": 30,
        "tcp_connections": tcp_count,
        "udp_connections": udp_count,
        "threads": thread_count,
    }


def collect_dependency_doctor(config: BotConfig) -> dict[str, Any]:
    """Diagnostica dependencias, binarios y rutas en disco fuera de /tmp para Pterodactyl."""
    tmpdir = os.environ.get("TMPDIR", "") or tempfile.gettempdir()
    tmp_outside_ram = not str(tmpdir).startswith(("/tmp", "/var/tmp"))
    disk_writable = False
    try:
        config.work_dir.mkdir(parents=True, exist_ok=True)
        probe = config.work_dir / ".doctor_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        disk_writable = True
    except OSError:
        disk_writable = False

    pkg_ok, exe_path, pw_root, pw_outside_tmp = verify_playwright_readiness(config.bin_dir)
    missing_so = (
        find_missing_shared_libs(exe_path, build_disk_safe_env(config.bin_dir))
        if exe_path is not None
        else []
    )
    ff = str(config.bin_dir / "ffmpeg") if (config.bin_dir / "ffmpeg").is_file() else shutil.which("ffmpeg")
    fp = str(config.bin_dir / "ffprobe") if (config.bin_dir / "ffprobe").is_file() else shutil.which("ffprobe")
    return {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "tmpdir": str(tmpdir),
        "tmp_outside_ram": tmp_outside_ram,
        "disk_writable": disk_writable,
        "ffmpeg": bool(ff and fp),
        "ytdlp": bool(_detect_ytdlp(config.bin_dir)),
        "sevenzip": bool(_detect_7zz(config.bin_dir)),
        "tgcrypto": has_tgcrypto(),
        "curl_cffi": has_curl_cffi(),
        "mega_crypto": has_mega_crypto(),
        "libtorrent": has_libtorrent(),
        "playwright_pkg": pkg_ok,
        "chromium_exe": str(exe_path) if exe_path else "",
        "pw_root": str(pw_root),
        "pw_outside_tmp": pw_outside_tmp,
        "missing_so": missing_so,
    }


def format_antiflood_report(snap: dict[str, Any]) -> str:
    tg_lbl = "ACTIVO (C-ext rápida)" if snap.get("tgcrypto_active") else "INACTIVO (AES Python lento)"
    dht_lbl = "ON" if snap.get("torrent_dht") else "OFF"
    utp_lbl = "ON" if snap.get("torrent_utp") else "OFF"
    return (
        "[ANTIFLOOD & VELOCIDAD]\n"
        f"  Trabajos simultáneos : {snap['max_concurrent_jobs']} (estricto secuencial)\n"
        f"  MTProto Telegram     : máx {snap['mtproto_sockets']} sockets / {snap['mtproto_workers']} en vuelo · TgCrypto={tg_lbl}\n"
        f"  Web HTTP / yt-dlp    : {snap['http_workers']} rangos / {snap['ytdlp_fragments']} fragmentos\n"
        f"  Torrents P2P         : DHT={dht_lbl} · uTP={utp_lbl} · máx {snap['torrent_max_peers']} peers TCP\n"
        f"  Proceso actual (PID) : TCP={snap['tcp_connections']} · UDP={snap['udp_connections']} · Hilos={snap['threads']}"
    )


def format_doctor_report(doc: dict[str, Any]) -> str:
    def _yn(v: bool) -> str:
        return "OK" if v else "FALTA"

    missing_so = doc.get("missing_so") or []
    so_lbl = "OK" if not missing_so else f"Faltan {len(missing_so)} ({', '.join(missing_so[:5])})"
    return (
        "[DOCTOR PTERODACTYL]\n"
        f"  Python / Disco       : v{doc['python']} · escritura={'OK' if doc['disk_writable'] else 'ERROR'}\n"
        f"  TMPDIR fuera /tmp    : {'OK' if doc['tmp_outside_ram'] else 'AVISO'} ({doc['tmpdir']})\n"
        f"  Binarios multimedia  : FFmpeg={_yn(doc['ffmpeg'])} · yt-dlp={_yn(doc['ytdlp'])} · 7zz={_yn(doc['sevenzip'])}\n"
        f"  Paquetes clave       : TgCrypto={_yn(doc['tgcrypto'])} · curl-cffi={_yn(doc['curl_cffi'])} · MegaAES={_yn(doc['mega_crypto'])} · libtorrent={_yn(doc['libtorrent'])}\n"
        f"  Playwright/Chromium  : pkg={_yn(doc['playwright_pkg'])} · exe={'OK' if doc['chromium_exe'] else 'FALTA'} · libs={so_lbl}"
    )


class ModuleAuditor:
    """Ejecuta comprobaciones funcionales de todos los plugins y subsistemas del bot."""

    def __init__(
        self,
        client: Client,
        config: BotConfig,
        db: Database,
        queue_mgr: QueueManager,
        direct_store: DirectLinkStore,
        user_session: UserSessionManager,
        live_monitor: LiveChannelMonitor | None = None,
        self_healer: SelfHealingSupervisor | None = None,
    ) -> None:
        self.client = client
        self.config = config
        self.db = db
        self.queue_mgr = queue_mgr
        self.direct_store = direct_store
        self.user_session = user_session
        self.live_monitor = live_monitor
        self.self_healer = self_healer
        self.latest_report: AuditReport | None = None

    async def _run_check(
        self,
        name: str,
        category: str,
        fn: Any,
    ) -> ModuleCheckResult:
        t0 = time.perf_counter()
        try:
            res = fn()
            if asyncio.iscoroutine(res):
                res = await res
            status, detail = res
            ms = (time.perf_counter() - t0) * 1000.0
            return ModuleCheckResult(
                name=name,
                category=category,
                status=status,
                detail=str(detail),
                latency_ms=ms,
            )
        except Exception as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            return ModuleCheckResult(
                name=name,
                category=category,
                status="fail",
                detail=f"{type(exc).__name__}: {str(exc)[:140]}",
                latency_ms=ms,
            )

    async def run_full_audit(self, trigger: str = "manual") -> AuditReport:
        t_start = time.perf_counter()
        checks: list[ModuleCheckResult] = []

        async def chk_syntax() -> tuple[CheckStatus, str]:
            files = await asyncio.to_thread(discover_bot_python_files, self.config.base_dir)
            ok, errs = await asyncio.to_thread(compile_check_bot_files, self.config.base_dir)
            if ok:
                return "ok", f"{len(files)} archivos compilados sin errores"
            return "fail", "; ".join(errs[:3])

        async def chk_database() -> tuple[CheckStatus, str]:
            conn = self.db._conn
            if conn is None:
                return "fail", "Conexión SQLite cerrada"
            async with conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ) as cur:
                tables = {row[0] for row in await cur.fetchall()}
            required = {"users", "settings", "stats", "watched_channels", "processed_history", "queue_jobs"}
            missing = sorted(required - tables)
            if missing:
                return "fail", f"Faltan tablas: {', '.join(missing)}"
            return "ok", f"SQLite OK ({len(tables)} tablas activas)"

        async def chk_ffmpeg() -> tuple[CheckStatus, str]:
            ff = str(self.config.bin_dir / "ffmpeg") if (self.config.bin_dir / "ffmpeg").is_file() else shutil.which("ffmpeg")
            fp = str(self.config.bin_dir / "ffprobe") if (self.config.bin_dir / "ffprobe").is_file() else shutil.which("ffprobe")
            if not ff or not fp:
                return "fail", "ffmpeg o ffprobe no encontrados"
            has_265 = await is_encoder_available("libx265")
            has_264 = await is_encoder_available("libx264")
            if not (has_265 or has_264):
                return "fail", "Sin codificadores libx264/libx265"
            has_av1 = await is_encoder_available("libsvtav1")
            codecs = [c for c, ok in (("H.265", has_265), ("H.264", has_264), ("AV1", has_av1)) if ok]
            return "ok", f"Operativo ({', '.join(codecs)})"

        async def chk_hosts() -> tuple[CheckStatus, str]:
            samples = {
                "https://gofile.io/d/test": "gofile",
                "https://pixeldrain.com/u/test": "pixeldrain",
                "https://www.mediafire.com/file/abc/x.mp4": "mediafire",
                "https://drive.google.com/file/d/abc/view": "gdrive",
            }
            for url, expected in samples.items():
                got = identify_file_host(url)
                if got != expected:
                    return "fail", f"Router host falló en {expected}: devolvió {got}"
            health = get_host_health_snapshot()
            cooling = [
                f"{h} ({int(v['cooldown_remaining_sec'])}s)"
                for h, v in health.items()
                if float(v.get("cooldown_remaining_sec", 0.0)) > 0
            ]
            if cooling:
                return "warn", f"Hosts en enfriamiento temporal: {', '.join(cooling)}"
            return "ok", "GoFile, Pixeldrain, MediaFire, Drive y mirrors OK"

        async def chk_downloaders() -> tuple[CheckStatus, str]:
            yt = await asyncio.to_thread(_detect_ytdlp, self.config.bin_dir)
            curl_ok = await asyncio.to_thread(has_curl_cffi)
            lt_ok = has_libtorrent()
            mag_ok = is_magnet_link("magnet:?xt=urn:btih:0123456789abcdef")
            if not yt:
                return "fail", "yt-dlp no disponible"
            if not mag_ok:
                return "fail", "Detector magnet falló"
            extras = [
                f"curl-cffi={'OK' if curl_ok else 'no'}",
                f"libtorrent={'OK' if lt_ok else 'bajo demanda'}",
            ]
            return "ok", f"yt-dlp activo ({', '.join(extras)})"

        async def chk_archives() -> tuple[CheckStatus, str]:
            exe = await asyncio.to_thread(_detect_7zz, self.config.bin_dir)
            if not self.config.workspace_dir.exists():
                return "fail", "Directorio /ls no accesible"
            resolve_workspace_path(self.config.workspace_dir, "")
            if not exe:
                return "warn", "Solo ZIP nativo (falta 7zz/unrar para RAR/7z)"
            return "ok", f"Extractor activo ({Path(exe).name})"

        async def chk_sniffer() -> tuple[CheckStatus, str]:
            master = (
                "#EXTM3U\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n"
                "720/index.m3u8\n"
            )
            vars_ok = parse_hls_master_text(master, "https://cdn.example.com/master.m3u8")
            caps = detect_chapters_from_candidates(
                "https://site.example/serie-cap-1",
                "Cap 1",
                [
                    ("https://site.example/serie-cap-1", "Cap 1"),
                    ("https://site.example/serie-cap-2", "Cap 2"),
                ],
            )
            rng = parse_episode_range("1-2", caps)
            s_slug, s_num, e_num, s_title = parse_series_season_episode(
                "https://old.donghualife.com/episode/alquimia-suprema-2-episodio-x1"
            )
            fmt_sample = SeriesEpisode(s_title, s_num, e_num or 1, f"E{(e_num or 1):02d}", s_title, "").formatted_filename()
            if len(vars_ok) != 1 or len(caps) != 2 or len(rng) != 2 or s_num != 2 or e_num != 1 or "T02E01" not in fmt_sample:
                return "fail", "Fallo en parser HLS, capítulos o extractor de series"
            pkg_ok, exe_path, _, outside_tmp = verify_playwright_readiness(self.config.bin_dir)
            if not pkg_ok:
                return "warn", "Parsers OK · Playwright no instalado (captura JS limitada)"
            if exe_path is None:
                return "warn", "Parsers y Playwright OK · falta descargar Chromium"
            if not outside_tmp:
                return "warn", f"Chromium detectado en ruta temporal ({exe_path.name})"
            return "ok", f"Playwright + Chromium ({exe_path.name}) OK fuera de /tmp"

        async def chk_queue() -> tuple[CheckStatus, str]:
            if not self.queue_mgr._running:
                return "fail", "Cola detenida (_running=False)"
            alive_workers = sum(1 for t in self.queue_mgr._workers if not t.done())
            maint_alive = self.queue_mgr._maint_task is not None and not self.queue_mgr._maint_task.done()
            if alive_workers < len(self.queue_mgr._workers) or not maint_alive:
                return "fail", f"Workers vivos: {alive_workers}/{len(self.queue_mgr._workers)}, maint={maint_alive}"
            return "ok", f"{alive_workers} workers activos · concurrencia {self.queue_mgr.concurrency_limit}"

        async def chk_live_monitor() -> tuple[CheckStatus, str]:
            if self.live_monitor is None:
                return "fail", "LiveChannelMonitor no inicializado"
            if not self.live_monitor._running or self.live_monitor._task is None or self.live_monitor._task.done():
                return "fail", "Tarea de sondeo /canales caída"
            channels = await self.db.list_watched_channels(only_enabled=True)
            return "ok", f"Activo ({len(channels)} canales vigilados)"

        async def chk_delivery() -> tuple[CheckStatus, str]:
            if self.direct_store.enabled and not self.direct_store.is_healthy():
                return "fail", "Servidor HTTP de enlaces directos caído"
            http_lbl = "HTTP activo" if self.direct_store.enabled else "GoFile/Buzzheavier"
            sess_lbl = "Cuenta Premium 4GB" if (self.user_session.is_connected and self.user_session.is_premium) else (
                "Cuenta conectada" if self.user_session.is_connected else "Solo bot (2GB)"
            )
            return "ok", f"{http_lbl} · {sess_lbl}"

        async def chk_healer_and_handlers() -> tuple[CheckStatus, str]:
            dispatcher = getattr(self.client, "dispatcher", None)
            groups = getattr(dispatcher, "groups", {}) if dispatcher is not None else {}
            total_handlers = sum(len(v) for v in groups.values()) if isinstance(groups, dict) else 0
            if dispatcher is not None and total_handlers == 0:
                return "fail", "Sin handlers registrados en el cliente Hydrogram"
            if self.self_healer is not None and (
                not self.self_healer._running
                or self.self_healer._task is None
                or self.self_healer._task.done()
            ):
                return "fail", "Supervisor de auto-reparación detenido"
            return "ok", f"{total_handlers or 'OK'} handlers activos · Auto-reparación vigilando"

        async def chk_network_and_speed() -> tuple[CheckStatus, str]:
            snap = await asyncio.to_thread(collect_antiflood_snapshot, self.config, self.queue_mgr)
            base_txt = (
                f"1 trabajo · {snap['mtproto_sockets']} sockets/{snap['mtproto_workers']} partes · "
                f"DHT={'ON' if snap['torrent_dht'] else 'OFF'} · TCP={snap['tcp_connections']}/UDP={snap['udp_connections']}"
            )
            if not snap["tgcrypto_active"]:
                return "warn", f"TgCrypto inactivo (subida limitada) · {base_txt}"
            return "ok", f"TgCrypto OK · {base_txt}"

        specs = [
            ("Sintaxis e Imports", "Núcleo", chk_syntax),
            ("SQLite y Tablas", "Núcleo", chk_database),
            ("FFmpeg / Codecs", "Multimedia", chk_ffmpeg),
            ("Extractores de Hosts", "Descargas", chk_hosts),
            ("yt-dlp & Torrents", "Descargas", chk_downloaders),
            ("Explorador /ls & 7zz", "Archivos", chk_archives),
            ("Sniffer Web & Caps", "Streaming", chk_sniffer),
            ("Cola FIFO Workers", "Servicios", chk_queue),
            ("Monitor /canales", "Servicios", chk_live_monitor),
            ("Entrega >2GB & Cuenta", "Servicios", chk_delivery),
            ("Red Rápida & Escudo", "Sistema", chk_network_and_speed),
            ("Handlers & Supervisor", "Sistema", chk_healer_and_handlers),
        ]

        for name, cat, fn in specs:
            checks.append(await self._run_check(name, cat, fn))

        total_ms = (time.perf_counter() - t_start) * 1000.0
        report = AuditReport(
            checked_at=time.time(),
            trigger=trigger,
            results=checks,
            total_ms=total_ms,
        )
        self.latest_report = report
        return report


def format_audit_report(report: AuditReport, max_len: int = 3800) -> str:
    trigger_labels = {
        "manual": "Auditoría Manual (/audit)",
        "startup": "Auditoría de Arranque",
        "post_update": "Auditoría Post-Actualización (/update)",
        "post_crash": "Auditoría Post-Recuperación",
    }
    title = trigger_labels.get(report.trigger, "Auditoría de Módulos")
    badge = "✅ **Todo Operativo**" if report.overall_ok and report.warn_count == 0 else (
        "⚠️ **Operativo con Avisos**" if report.overall_ok else "❌ **Se Detectaron Fallos**"
    )

    lines = [
        f"🧪 **{title}**",
        f"`{DIVIDER}`",
        f"{badge} · `{report.ok_count} OK` · `{report.warn_count} avisos` · `{report.fail_count} fallos` *({report.total_ms:.0f} ms)*",
        "",
    ]

    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    for idx, item in enumerate(report.results):
        branch = "└" if idx == len(report.results) - 1 else "├"
        icon = icons.get(item.status, "•")
        lines.append(
            f"{branch} {icon} **{safe_code(item.name, 48)}** *({item.latency_ms:.0f} ms)*\n"
            f"   `{safe_code(item.detail, 140)}`"
        )

    out = "\n".join(lines)
    if len(out) > max_len:
        out = out[: max_len - 4] + "\n..."
    return out
