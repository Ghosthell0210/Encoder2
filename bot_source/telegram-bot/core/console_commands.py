"""Comandos interactivos desde la consola de Pelican / Pterodactyl (stdin)."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from core.database import Database
from core.ffmpeg_bootstrap import verify_playwright_readiness
from core.git_updater import pull_from_github_detailed, restart_process
from core.logger_setup import read_last_log_lines
from core.module_auditor import (
    collect_antiflood_snapshot,
    collect_dependency_doctor,
    format_antiflood_report,
    format_doctor_report,
)
from core.queue_manager import QueueManager
from core.user_session import UserSessionManager

logger = logging.getLogger("hydrocompress.console")


def _print_console(msg: str) -> None:
    print(msg, flush=True)


async def console_command_loop(
    db: Database,
    queue_mgr: QueueManager,
    user_session: UserSessionManager,
    log_file: Path | None = None,
) -> None:
    """Lee líneas de stdin en segundo plano para controlar login, diagnóstico, update y logs desde consola."""
    _print_console(
        "\n[CONSOLA] Comandos disponibles: status | doctor | antiflood | login | logout | logs | errors | update | help\n"
        "[CONSOLA] Escribe 'doctor' para revisar dependencias o 'antiflood' para verificar sockets y velocidad.\n"
    )

    console_login_active = False

    while True:
        try:
            raw_line = await asyncio.to_thread(sys.stdin.readline)
        except asyncio.CancelledError:
            break
        except Exception:
            break

        if raw_line == "":
            break

        text = raw_line.strip()
        if not text:
            continue

        if console_login_active and user_session.login_in_progress:
            if text.lower() in {"cancel", "cancelar", "salir", "exit"}:
                await user_session.cancel_login()
                console_login_active = False
                _print_console("[LOGIN] Inicio de sesión cancelado.")
                continue

            stage = user_session.current_stage
            try:
                if stage == "phone":
                    await user_session.submit_phone(text)
                    _print_console(
                        "[LOGIN] Código enviado a tu app de Telegram.\n"
                        "[LOGIN] Escribe el código recibido (ej. 12345) o 'cancelar':"
                    )
                elif stage == "code":
                    done, _msg, session_str = await user_session.submit_code(text)
                    if done and session_str:
                        await db.set_setting("user_session_string", session_str)
                        console_login_active = False
                        _print_console(
                            f"[LOGIN] ✅ Sesión iniciada correctamente: {user_session.status_label()}\n"
                            "[LOGIN] Sesión guardada en base de datos local (data/bot.db)."
                        )
                    else:
                        _print_console(
                            "[LOGIN] Tu cuenta tiene verificación en dos pasos (2FA).\n"
                            "[LOGIN] Escribe tu contraseña 2FA o 'cancelar':"
                        )
                elif stage == "password":
                    _msg, session_str = await user_session.submit_password(text)
                    await db.set_setting("user_session_string", session_str)
                    console_login_active = False
                    _print_console(
                        f"[LOGIN] ✅ Sesión 2FA iniciada correctamente: {user_session.status_label()}\n"
                        "[LOGIN] Sesión guardada en base de datos local (data/bot.db)."
                    )
            except Exception as exc:
                _print_console(f"[LOGIN] ⚠️ Error: {exc}")
                if not user_session.login_in_progress:
                    console_login_active = False
            continue

        cmd = text.lower().lstrip("/")

        if cmd == "login":
            await user_session.begin_login()
            console_login_active = True
            _print_console(
                "\n[LOGIN] ═══ Inicio de sesión de cuenta de Telegram ═══\n"
                "[LOGIN] Escribe tu número de teléfono con código de país (ej. +5215512345678)\n"
                "[LOGIN] (Escribe 'cancelar' para abortar):"
            )

        elif cmd == "logout":
            await user_session.cancel_login()
            await user_session.stop()
            await db.set_setting("user_session_string", "")
            console_login_active = False
            _print_console("[CONSOLA] 🔌 Cuenta de Telegram desconectada y sesión borrada.")

        elif cmd == "status":
            active, pending = queue_mgr.get_queue_snapshot()
            pkg_ok, exe_path, pw_root, outside_tmp = verify_playwright_readiness()
            _print_console(
                f"[ESTADO] Cuenta Telegram: {user_session.status_label()} | "
                f"Cola: {len(active)}/{queue_mgr.concurrency_limit} activos, {len(pending)} en espera | "
                f"Hilos/trabajo: {queue_mgr.threads_per_job()}\n"
                f"[ESTADO] Playwright: {'OK' if pkg_ok else 'Falta'} | "
                f"Chromium: {exe_path or 'No encontrado'} | "
                f"Ruta: {pw_root} (fuera de /tmp: {'Sí' if outside_tmp else 'No'})"
            )

        elif cmd == "logs":
            if log_file is None:
                _print_console("[LOGS] Archivo de log no configurado.")
            else:
                _print_console(f"\n[LOGS] Últimas 35 líneas ({log_file}):\n{read_last_log_lines(log_file, lines=35)}\n")

        elif cmd in {"errors", "errores"}:
            if log_file is None:
                _print_console("[LOGS] Archivo de log no configurado.")
            else:
                _print_console(
                    f"\n[ERRORES] Últimos errores/avisos ({log_file}):\n"
                    f"{read_last_log_lines(log_file, lines=35, errors_only=True)}\n"
                )

        elif cmd == "update" or cmd.startswith("update "):
            custom_note = text.split(None, 1)[1].strip() if " " in text else ""
            _print_console("[UPDATE] Sincronizando con GitHub...")
            ok, msg, changed, summary = await pull_from_github_detailed(
                Path.cwd(),
                app_dir=queue_mgr.config.base_dir,
                custom_note=custom_note,
            )
            _print_console(f"[UPDATE] {msg}")
            if ok and changed:
                await db.set_setting("pending_post_update_audit", "1")
                if summary:
                    await db.set_setting("pending_update_channel_notice", summary)
                _print_console("[UPDATE] Reiniciando bot con la nueva versión...")
                restart_process()

        elif cmd == "doctor":
            doc = await asyncio.to_thread(collect_dependency_doctor, queue_mgr.config)
            _print_console("\n" + format_doctor_report(doc) + "\n")

        elif cmd in {"antiflood", "net", "red"}:
            snap = await asyncio.to_thread(collect_antiflood_snapshot, queue_mgr.config, queue_mgr)
            _print_console("\n" + format_antiflood_report(snap) + "\n")

        elif cmd == "help":
            _print_console(
                "[CONSOLA] Comandos:\n"
                "  doctor    - Revisar dependencias, permisos de disco, FFmpeg, TgCrypto y Chromium\n"
                "  antiflood - Verificar límites anti-flood, sockets MTProto y conexiones TCP/UDP activas\n"
                "  login     - Iniciar sesión con tu cuenta de Telegram (teléfono + código + 2FA)\n"
                "  logout    - Cerrar y borrar la sesión de la cuenta de Telegram\n"
                "  status    - Ver estado de la cuenta vinculada y la cola\n"
                "  logs      - Mostrar las últimas 35 líneas de data/bot.log\n"
                "  errors    - Mostrar los últimos errores y advertencias de data/bot.log\n"
                "  update    - Descargar la última versión desde GitHub y reiniciar\n"
                "  help      - Mostrar esta ayuda"
            )

        else:
            _print_console(
                f"[CONSOLA] Comando no reconocido: '{text}'. "
                "Escribe 'doctor', 'antiflood', 'status', 'logs', 'errors', 'login', 'logout', 'update' o 'help'."
            )
