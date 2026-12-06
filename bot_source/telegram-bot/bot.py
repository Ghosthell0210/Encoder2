"""Punto de entrada principal del Bot de Compresión de Videos para Telegram.

Arquitectura 100% Telegram nativa (sin panel web), construida con Hydrogram +
TgCrypto + FFmpeg para panel.plugged.host (Egg Python Generic Pelican/Pterodactyl).
Incluye auto-instalación rootless de FFmpeg/FFprobe, registro automático de
comandos nativos de Telegram y soporte opcional de cuenta (/login) para 4 GB Premium.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import shutil
import signal
import site
import sys
import tempfile

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(line_buffering=True)
        except Exception:
            logging.getLogger("hydrocompress").warning("Error reconfigurando line_buffering en stream", exc_info=True)

_CONTAINER_BASE = Path("/home/container") if Path("/home/container").exists() else Path(__file__).resolve().parent
_raw_tmp = os.environ.get("TMPDIR", "").strip()
_CONTAINER_TMP = Path(_raw_tmp) if (_raw_tmp and not _raw_tmp.startswith(("/tmp", "/var/tmp"))) else (Path("/home/container/tmp") if Path("/home/container").exists() else (_CONTAINER_BASE / "tmp"))
_CONTAINER_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or ("/home/container/.cache" if Path("/home/container").exists() else str(_CONTAINER_BASE / ".cache")))
_CONTAINER_PW = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or ("/home/container/.playwright" if Path("/home/container").exists() else str(_CONTAINER_BASE / ".playwright")))

_CONTAINER_TMP.mkdir(parents=True, exist_ok=True)
_CONTAINER_CACHE.mkdir(parents=True, exist_ok=True)
(_CONTAINER_CACHE / "config").mkdir(parents=True, exist_ok=True)
(_CONTAINER_CACHE / "data").mkdir(parents=True, exist_ok=True)
_CONTAINER_PW.mkdir(parents=True, exist_ok=True)

os.environ["TMPDIR"] = str(_CONTAINER_TMP)
os.environ["TEMP"] = str(_CONTAINER_TMP)
os.environ["TMP"] = str(_CONTAINER_TMP)
os.environ["XDG_CACHE_HOME"] = str(_CONTAINER_CACHE)
os.environ["XDG_CONFIG_HOME"] = str(_CONTAINER_CACHE / "config")
os.environ["XDG_DATA_HOME"] = str(_CONTAINER_CACHE / "data")
os.environ["PIP_CACHE_DIR"] = str(_CONTAINER_CACHE / "pip")
os.environ["npm_config_cache"] = str(_CONTAINER_CACHE / "npm")
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_CONTAINER_PW)
tempfile.tempdir = str(_CONTAINER_TMP)

try:
    if os.access("/etc/resolv.conf", os.W_OK):
        with open("/etc/resolv.conf", "r", encoding="utf-8") as _rf:
            _r_content = _rf.read()
        if "1.1.1.1" not in _r_content and "8.8.8.8" not in _r_content:
            with open("/etc/resolv.conf", "a", encoding="utf-8") as _wf:
                _wf.write("\nnameserver 1.1.1.1\nnameserver 8.8.8.8\n")
except Exception:
    pass

_py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
for _site_cand in (
    Path("/home/container/.local/lib") / _py_ver / "site-packages",
    _CONTAINER_BASE / ".local" / "lib" / _py_ver / "site-packages",
):
    if _site_cand.is_dir() and str(_site_cand) not in sys.path:
        site.addsitedir(str(_site_cand))

_MAIN_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_MAIN_LOOP)

from hydrogram import Client, idle
from hydrogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from config import BotConfig
from core import net_guard
from core.console_commands import console_command_loop
from core.database import Database
from core.ffmpeg_bootstrap import (
    ensure_7zz,
    ensure_curl_cffi,
    ensure_ffmpeg,
    ensure_libtorrent,
    ensure_mega_crypto,
    ensure_playwright_chromium,
    ensure_tgcrypto,
    ensure_ytdlp,
    has_curl_cffi,
    has_libtorrent,
    verify_playwright_readiness,
)
from core.ffmpeg_engine import is_encoder_available
from core.job_log_capture import install_job_log_handler
from core.live_monitor import LiveChannelMonitor
from core.logger_setup import setup_logging
from core.module_auditor import ModuleAuditor
from core.queue_manager import QueueManager
from core.self_healer import RESTART_EXIT_CODE, SelfHealingSupervisor
from core.uploader import DirectLinkStore
from core.user_session import UserSessionManager
from handlers.admin_handlers import register_admin_handlers
from handlers.user_handlers import register_user_handlers
from sites.animeyt import AnimeYTHandler
from sites.compucalitv import CompucaliTVHandler
from sites.registry import register_site_handler
from sites.seriesdonghua import SeriesDonghuaHandler
from sites.xiansear import XiansearHandler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("hydrocompress")

USER_BOT_COMMANDS: list[BotCommand] = [
    BotCommand("start", "Inicio rápido y menú principal"),
    BotCommand("buscar", "Buscar en CompucaliTV y AnimeYT"),
    BotCommand("anime", "Buscar anime directo en AnimeYT"),
    BotCommand("help", "Guía de uso y lista de comandos"),
    BotCommand("leech", "Modo Leech o /leech <url> (bajar sin comprimir)"),
    BotCommand("ls", "Explorar archivos del servidor y descomprimir"),
    BotCommand("unzip", "Descomprimir .zip/.rar/.7z en /ls (con o sin clave)"),
    BotCommand("extract", "Descomprimir archivo o enlace .zip/.rar/.7z en /ls"),
    BotCommand("auto", "Activar o desactivar Modo Lotes automático"),
    BotCommand("canal", "Configurar canal donde enviar los resultados"),
    BotCommand("canales", "Seguir canales en vivo y gestionar anti-duplicados"),
    BotCommand("seguir", "Seguir serie o anime para recibir nuevos capítulos"),
    BotCommand("mediainfo", "Ficha técnica MediaInfo (responde a un video)"),
    BotCommand("ss", "Cuadrícula 3×3 de capturas (responde a un video)"),
    BotCommand("queue", "Ver cola de compresión y trabajos activos"),
    BotCommand("cancel", "Cancelar tus trabajos activos o en cola"),
    BotCommand("stats", "Ver videos comprimidos y espacio ahorrado"),
    BotCommand("setthumb", "Fijar miniatura (responde a una foto)"),
    BotCommand("delthumb", "Borrar miniatura personalizada"),
    BotCommand("setwatermark", "Guardar marca de agua para tus videos"),
    BotCommand("delwatermark", "Borrar marca de agua guardada"),
    BotCommand("id", "Mostrar tu ID de Telegram"),
]

OWNER_BOT_COMMANDS: list[BotCommand] = [
    *USER_BOT_COMMANDS,
    BotCommand("live", "Ver usuarios activos, CPU y RAM en tiempo real"),
    BotCommand("admin", "Panel del servidor, recursos y alertas"),
    BotCommand("usage", "Consumo real de RAM, CPU y disco por video"),
    BotCommand("logs", "Ver últimos errores o descargar bot.log"),
    BotCommand("update", "Actualizar el bot desde GitHub y reiniciar"),
    BotCommand("restart", "Reiniciar el bot de forma segura"),
    BotCommand("reiniciar", "Reiniciar el bot (avisa si hay trabajos en cola)"),
    BotCommand("proxy", "Configurar o probar proxies anti-bloqueo"),
    BotCommand("audit", "Auditar salud de todos los módulos y plugins"),
    BotCommand("users", "Ver usuarios autorizados (lista blanca)"),
    BotCommand("adduser", "Autorizar usuario por ID"),
    BotCommand("deluser", "Quitar usuario de la lista blanca"),
    BotCommand("purge", "Limpiar archivos y enlaces temporales"),
    BotCommand("cancelall", "Cancelar todos los trabajos activos/en cola"),
    BotCommand("login", "Vincular cuenta Telegram (Premium 4 GB)"),
    BotCommand("logout", "Desconectar cuenta Telegram vinculada"),
    BotCommand("setdump", "Configurar canal puente para 2–4 GB"),
]


async def _sync_bot_commands(app: Client, owner_id: int) -> None:
    """Registra el menú nativo '/' en Telegram separado por rol (usuarios vs dueño)."""
    try:
        await app.set_bot_commands(USER_BOT_COMMANDS, scope=BotCommandScopeDefault())
        logger.debug("Menú de comandos de usuario registrado (%d comandos).", len(USER_BOT_COMMANDS))
    except Exception as exc:
        logger.warning("No se pudieron registrar los comandos por defecto: %s", exc)

    try:
        await app.set_bot_commands(
            OWNER_BOT_COMMANDS,
            scope=BotCommandScopeChat(chat_id=owner_id),
        )
        logger.debug("Menú de comandos de dueño registrado para %s (%d comandos).", owner_id, len(OWNER_BOT_COMMANDS))
    except Exception as exc:
        logger.warning("No se pudo registrar el menú extendido del dueño (%s): %s", owner_id, exc)


def _check_tgcrypto(bin_dir: Path | None = None) -> None:
    if ensure_tgcrypto(bin_dir):
        logger.info("TgCrypto C-extension activa: cifrado MTProto a máxima velocidad.")
        return
    try:
        import tgcrypto  # noqa: F401

        logger.info("TgCrypto C-extension activa: transferencias MTProto a máxima velocidad.")
    except ImportError:
        logger.warning(
            "TgCrypto no disponible en este entorno (se usa AES puro Python). "
            "Para máxima velocidad instala `tgcrypto-c` (Python 3.12+) o `tgcrypto`."
        )


def _clean_startup_temps(config: BotConfig) -> None:
    shutil.rmtree(config.work_dir, ignore_errors=True)
    config.work_dir.mkdir(parents=True, exist_ok=True)
    config.links_dir.mkdir(parents=True, exist_ok=True)
    config.workspace_dir.mkdir(parents=True, exist_ok=True)


async def _bootstrap_heavy_packages(config: BotConfig) -> None:
    """Instala en segundo plano curl-cffi, crypto Mega, libtorrent y Playwright + Chromium fuera de /tmp."""
    logger.info(
        "Verificando dependencias pesadas fuera de /tmp (TMPDIR=%s | PLAYWRIGHT_BROWSERS_PATH=%s)...",
        os.environ.get("TMPDIR", ""),
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
    )
    try:
        mega_ok = await asyncio.to_thread(ensure_mega_crypto, config.bin_dir)
        logger.debug("Bootstrap Mega crypto listo=%s", mega_ok)
    except Exception as exc:
        logger.debug("Bootstrap Mega crypto diferido: %s", exc)

    try:
        curl_ok = await asyncio.to_thread(ensure_curl_cffi, config.bin_dir)
        logger.debug("Bootstrap curl-cffi listo=%s", curl_ok)
    except Exception as exc:
        logger.debug("Bootstrap curl-cffi diferido: %s", exc)

    if os.getenv("AUTO_INSTALL_LIBTORRENT", "0").strip().lower() in {"1", "true", "yes"}:
        try:
            lt_ok = await asyncio.to_thread(ensure_libtorrent, config.bin_dir)
            logger.debug("Bootstrap libtorrent listo=%s", lt_ok)
        except Exception as exc:
            logger.debug("Bootstrap libtorrent diferido: %s", exc)
    else:
        logger.debug("libtorrent en modo bajo demanda (se instala solo si usas magnet/torrent).")

    if os.getenv("AUTO_INSTALL_PLAYWRIGHT", "1").strip() == "0":
        logger.info("AUTO_INSTALL_PLAYWRIGHT=0: instalación automática de Chromium desactivada.")
        return

    try:
        pw_ok, pw_msg = await asyncio.to_thread(ensure_playwright_chromium, config.bin_dir)
        pkg_ok, exe_path, pw_root, outside_tmp = verify_playwright_readiness(config.bin_dir)
        if pw_ok and pkg_ok:
            logger.info(
                "Playwright + Chromium verificados (fuera de /tmp=%s): %s | exe=%s | dir=%s",
                "sí" if outside_tmp else "no",
                pw_msg,
                exe_path or pw_root,
                pw_root,
            )
        else:
            logger.warning("Playwright/Chromium pendiente (se reintentará bajo demanda): %s", pw_msg)
    except Exception as exc:
        logger.warning("Error preparando Playwright/Chromium en segundo plano: %s", exc)


async def main() -> None:
    config = BotConfig.from_env()
    log_file = setup_logging(config.data_dir / "bot.log")
    install_job_log_handler()
    logger.info(
        "Rutas seguras en disco real activas | TMPDIR=%s | PLAYWRIGHT_BROWSERS_PATH=%s",
        os.environ.get("TMPDIR", ""),
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
    )
    logger.debug("Registro rotativo y Auto-Log por trabajo activos en: %s", log_file)

    ensure_ffmpeg(config.bin_dir)
    ytdlp_cmd = await asyncio.to_thread(ensure_ytdlp, config.bin_dir)
    if not ytdlp_cmd:
        logger.warning("yt-dlp no disponible al arranque; se reintentará al recibir enlaces.")
    curl_ok = await asyncio.to_thread(has_curl_cffi)
    sevenzip_exe = await asyncio.to_thread(ensure_7zz, config.bin_dir)
    if not sevenzip_exe:
        logger.debug("7zz no disponible al arranque.")
    av1_ok = await is_encoder_available("libsvtav1")
    logger.debug(
        "Binarios listos: yt-dlp=%s | curl-cffi=%s | 7zz=%s | libtorrent=%s | AV1=%s",
        bool(ytdlp_cmd),
        curl_ok,
        bool(sevenzip_exe),
        has_libtorrent(),
        av1_ok,
    )
    await asyncio.to_thread(_check_tgcrypto, config.bin_dir)
    _clean_startup_temps(config)

    db = Database(config.db_path)
    await db.init(
        owner_id=config.owner_id,
        default_access_mode=config.default_access_mode,
        default_concurrent_jobs=config.max_concurrent_jobs,
        default_max_threads=config.max_cpu_threads,
        default_uploader=config.large_file_uploader,
    )

    net_guard.get_net_guard().configure_limits(
        min_delay_sec=config.domain_min_delay_sec,
        max_backoff_sec=config.domain_max_backoff_sec,
    )
    saved_proxies = await db.get_setting("web_proxy_pool", "")
    raw_proxy_pool = saved_proxies.strip() or config.web_proxy_pool
    if raw_proxy_pool:
        try:
            configured_px = net_guard.configure_proxies(raw_proxy_pool)
            logger.info("Pool de proxies web cargado (%d proxy/proxies).", len(configured_px))
        except ValueError as exc:
            logger.warning("Configuración de proxies web ignorada (%s).", exc)

    direct_store = DirectLinkStore(config)
    user_session = UserSessionManager(config)

    saved_session = config.user_session_string or await db.get_setting("user_session_string", "")
    if saved_session:
        try:
            await user_session.start_with_session(saved_session)
        except Exception as exc:
            logger.warning("No se pudo iniciar la sesión de cuenta Telegram guardada: %s", exc)

    app = Client(
        name=str(config.data_dir / "hydrocompress"),
        api_id=config.api_id,
        api_hash=config.api_hash,
        bot_token=config.bot_token,
        workers=8,
        max_concurrent_transmissions=6,
    )

    queue_mgr = QueueManager(
        client=app,
        config=config,
        db=db,
        direct_store=direct_store,
        user_session=user_session,
    )
    live_monitor = LiveChannelMonitor(
        client=app,
        config=config,
        db=db,
        queue_mgr=queue_mgr,
    )
    self_healer = SelfHealingSupervisor(
        client=app,
        config=config,
        db=db,
        queue_mgr=queue_mgr,
        direct_store=direct_store,
        user_session=user_session,
        live_monitor=live_monitor,
    )
    module_auditor = ModuleAuditor(
        client=app,
        config=config,
        db=db,
        queue_mgr=queue_mgr,
        direct_store=direct_store,
        user_session=user_session,
        live_monitor=live_monitor,
        self_healer=self_healer,
    )
    self_healer.install_loop_exception_handler(_MAIN_LOOP)

    restart_state = {"requested": False}

    async def _request_clean_restart() -> None:
        restart_state["requested"] = True
        if sys.platform != "win32":
            os.kill(os.getpid(), signal.SIGINT)
        else:
            raise SystemExit(RESTART_EXIT_CODE)

    register_admin_handlers(
        app,
        config,
        db,
        queue_mgr,
        user_session,
        module_auditor=module_auditor,
        self_healer=self_healer,
        on_restart_requested=_request_clean_restart,
    )
    register_user_handlers(app, config, db, queue_mgr, user_session, live_monitor=live_monitor)
    register_site_handler(SeriesDonghuaHandler())
    register_site_handler(XiansearHandler())
    register_site_handler(CompucaliTVHandler())
    register_site_handler(AnimeYTHandler())

    await direct_store.start()
    await app.start()
    if getattr(config, "default_output_channel_id", 0):
        try:
            await app.get_chat(config.default_output_channel_id)
        except Exception as exc:
            logger.debug("No se pudo precargar grupo destino %s: %s", config.default_output_channel_id, exc)
    await _sync_bot_commands(app, config.owner_id)
    await queue_mgr.start()
    await queue_mgr.restore_pending_jobs()
    await live_monitor.start()
    await self_healer.start()
    startup_audit_task = asyncio.create_task(self_healer.handle_startup_notices(module_auditor))
    heavy_bootstrap_task = asyncio.create_task(_bootstrap_heavy_packages(config))

    me = await app.get_me()
    cpu_tag = " auto" if config.cpu_auto_detected else ""
    ram_tag = " auto" if config.ram_auto_detected else ""
    disk_tag = " auto" if config.disk_auto_detected else ""
    logger.info(
        "Bot iniciado como @%s (ID: %s) | Presupuesto: %s%% CPU (%s hilos%s) · %.1f GiB RAM%s · %.1f GiB Disco%s | Cuenta: %s",
        me.username,
        me.id,
        config.max_cpu_threads * 100,
        config.max_cpu_threads,
        cpu_tag,
        config.max_ram_gb,
        ram_tag,
        config.max_disk_gb,
        disk_tag,
        user_session.status_label(),
    )
    torrent_dht_on = os.getenv("TORRENT_ENABLE_DHT", "").strip().lower() in {"1", "true", "yes"}
    logger.info(
        "Perfil de red: 1 trabajo a la vez | MTProto máx %d socket(s) / %d en vuelo | HTTP máx 6 rangos / 8 fragmentos | Torrent DHT=%s, uTP=False (máx 30 peers)",
        config.fast_transfer_sockets,
        config.fast_transfer_workers,
        torrent_dht_on,
    )

    console_task = asyncio.create_task(
        console_command_loop(db, queue_mgr, user_session, log_file=log_file)
    )

    try:
        await idle()
    finally:
        logger.info("Deteniendo bot y limpiando recursos...")
        heavy_bootstrap_task.cancel()
        startup_audit_task.cancel()
        console_task.cancel()
        await self_healer.stop()
        await live_monitor.stop()
        await queue_mgr.stop()
        await user_session.stop()
        await app.stop()
        await direct_store.stop()
        await db.close()
        logger.info("Apagado limpio completado.")

    if restart_state["requested"]:
        if os.getenv("HYDROCOMPRESS_SUPERVISED", "").strip() == "1":
            raise SystemExit(RESTART_EXIT_CODE)
        os.execv(sys.executable, [sys.executable, *sys.argv])


if __name__ == "__main__":
    try:
        _MAIN_LOOP.run_until_complete(main())
    except KeyboardInterrupt:
        pass
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        if code != 0:
            raise SystemExit(code)
