"""Handlers exclusivos del dueño/administrador (/admin, /live, /usage, /audit, /update, /login, etc.)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from hydrogram import Client, filters
from hydrogram.types import CallbackQuery, Message

from config import BotConfig
from core import net_guard
from core.database import Database
from core.ffmpeg_bootstrap import ensure_playwright_chromium
from core.git_updater import pull_from_github_detailed
from core.logger_setup import read_last_log_lines
from core.module_auditor import (
    ModuleAuditor,
    collect_antiflood_snapshot,
    format_audit_report,
    pre_restart_validate,
)
from core.queue_manager import QueueManager
from core.resource_monitor import quick_owner_telemetry, recommended_panel_specs, sample_live_resources
from core.ui_helpers import (
    DIVIDER,
    build_admin_keyboard,
    build_restart_confirm_keyboard,
    human_duration,
    human_size,
    safe_code,
    safe_edit_text,
    safe_reply_text,
)
from core.user_session import UserSessionManager
from core.web_sniffer import clear_failed_dns_cache

if TYPE_CHECKING:
    from core.self_healer import SelfHealingSupervisor

logger = logging.getLogger("hydrocompress.admin_handlers")


def register_admin_handlers(
    app: Client,
    config: BotConfig,
    db: Database,
    queue_mgr: QueueManager,
    user_session: UserSessionManager,
    module_auditor: ModuleAuditor | None = None,
    self_healer: SelfHealingSupervisor | None = None,
    on_restart_requested: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Registra todos los comandos y callbacks de administración exclusivos para OWNER_ID."""

    async def _is_owner(msg_or_cb: Message | CallbackQuery) -> bool:
        user = msg_or_cb.from_user
        return bool(user and user.id == config.owner_id)

    async def _render_admin_panel() -> tuple[str, object]:
        settings = await db.get_all_settings()
        access_mode = settings.get("access_mode", "private")
        max_jobs = int(settings.get("max_concurrent_jobs", str(queue_mgr.concurrency_limit)))
        threads = int(settings.get("max_threads", str(config.max_cpu_threads)))
        uploader = settings.get("large_file_uploader", config.large_file_uploader)
        alerts = settings.get("error_alerts", "1") == "1"

        active, pending = queue_mgr.get_queue_snapshot()
        telem = quick_owner_telemetry(config.work_dir, queue_mgr.threads_per_job())
        heals = self_healer.stats.internal_restarts if self_healer else 0
        restarts = self_healer.stats.process_restarts if self_healer else 0
        px_summary = net_guard.get_net_guard().proxy_status_summary()
        px_label = (
            f"ON ({px_summary['count']}: {px_summary['active_masked']})"
            if px_summary["enabled"]
            else "OFF (conexión directa)"
        )

        net_snap = await asyncio.to_thread(collect_antiflood_snapshot, config, queue_mgr)
        tg_badge = "TgCrypto OK" if net_snap["tgcrypto_active"] else "TgCrypto FALTA"
        dht_badge = "DHT=ON" if net_snap["torrent_dht"] else "DHT=OFF"

        text = (
            "🛠️ **Panel de Administración · HydroCompress**\n"
            f"`{DIVIDER}`\n"
            f"├ **Acceso:** `{'Público' if access_mode == 'public' else 'Privado (lista blanca)'}`\n"
            f"├ **Cola:** `{len(active)}/{max_jobs} activos` · `{len(pending)} en espera`\n"
            f"├ **CPU:** `{telem.cpu_pct:.1f}%` (`{threads} hilos`) · **Bot RAM:** `{human_size(telem.bot_ram_bytes)}`\n"
            f"├ **RAM Host:** `{human_size(telem.ram_used_bytes)} / {human_size(telem.ram_total_bytes)}`\n"
            f"├ **Disco Libre:** `{human_size(telem.disk_free_bytes)}`\n"
            f"├ **Red / Vel:** `{net_snap['mtproto_sockets']} sockets/{net_snap['mtproto_workers']} partes · {tg_badge} · {dht_badge} (TCP={net_snap['tcp_connections']}, UDP={net_snap['udp_connections']})`\n"
            f"├ **Subida >2GB:** `{uploader}`\n"
            f"├ **Proxies Web:** `{safe_code(px_label, 52)}`\n"
            f"├ **Cuenta Premium:** `{user_session.status_label()}`\n"
            f"└ **Auto-Reparación:** `{heals} internas · {restarts} proceso`"
        )
        kb = build_admin_keyboard(access_mode, max_jobs, threads, uploader, alerts)
        return text, kb

    pending_restart_tokens: dict[str, float] = {}

    def _prune_restart_tokens() -> None:
        now = time.monotonic()
        expired = [tok for tok, exp in pending_restart_tokens.items() if now >= exp]
        for tok in expired:
            pending_restart_tokens.pop(tok, None)

    async def _trigger_restart_flow(target_msg: Message, *, force: bool = False, edit_target: bool = False) -> None:
        if on_restart_requested is None:
            reply_fn = safe_edit_text if edit_target else safe_reply_text
            await reply_fn(target_msg, "⚠️ El reinicio limpio no está configurado en este entorno.")
            return

        active, pending = queue_mgr.get_queue_snapshot()
        if (active or pending) and not force:
            _prune_restart_tokens()
            token = secrets.token_hex(4)
            pending_restart_tokens[token] = time.monotonic() + 120.0
            lines = [
                "⚠️ **Hay trabajos en curso antes de reiniciar**",
                f"`{DIVIDER}`",
                f"├ **Activos:** `{len(active)}`",
                f"└ **En espera:** `{len(pending)}`",
            ]
            if active:
                lines.append("\n⚙️ **En ejecución ahora:**")
                for job in active[:4]:
                    lines.append(f"• `{job.job_id}` — `{safe_code(job.filename, 36)}` (`{safe_code(job.stage, 28)}`)")
            lines.append(
                "\nSi confirmas, se cancelarán los trabajos actuales y el bot se reiniciará de inmediato.\n"
                "*(Atajo directo: `/restart force` o `/reiniciar forzar`)*"
            )
            kb = build_restart_confirm_keyboard(token)
            if edit_target:
                await safe_edit_text(target_msg, "\n".join(lines), reply_markup=kb, disable_web_page_preview=True)
            else:
                await safe_reply_text(target_msg, "\n".join(lines), reply_markup=kb, disable_web_page_preview=True)
            return

        clear_failed_dns_cache()
        notice = (
            "♻️ **Forzando reinicio del bot ahora...**"
            if (active or pending)
            else "♻️ **Reiniciando bot ahora...**"
        )
        if edit_target:
            await safe_edit_text(target_msg, notice)
        else:
            await safe_reply_text(target_msg, notice)
        await asyncio.sleep(0.6)
        await on_restart_requested()

    @app.on_message(filters.command("admin"))
    async def cmd_admin(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        text, kb = await _render_admin_panel()
        await message.reply_text(text, reply_markup=kb, disable_web_page_preview=True)

    @app.on_message(filters.command("live"))
    async def cmd_live(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        wait = await message.reply_text("📡 **Tomando telemetría en vivo...**")
        snap = await sample_live_resources(
            work_dir=config.work_dir,
            links_dir=config.links_dir,
            bot_start_time=queue_mgr.bot_start_time,
            job_pids=queue_mgr.active_job_pids(),
        )
        active, pending = queue_mgr.get_queue_snapshot()

        lines = [
            "📡 **Telemetría en Tiempo Real (/live)**",
            f"`{DIVIDER}`",
            f"├ **Uptime:** `{human_duration(snap.uptime_sec)}`",
            f"├ **CPU Bot / Host:** `{snap.bot_tree_cpu_pct:.1f}%` / `{snap.host_cpu_pct:.1f}%`",
            f"├ **RAM Bot / Host:** `{human_size(snap.bot_tree_ram_bytes)}` / `{human_size(snap.host_ram_used_bytes)} de {human_size(snap.host_ram_total_bytes)}`",
            f"├ **Disco Temporal:** `{human_size(snap.temp_disk_bytes)}` · **Libre:** `{human_size(snap.disk_free_bytes)}`",
            f"└ **Cola:** `{len(active)} activos` · `{len(pending)} en espera`",
        ]
        if active:
            lines.append("\n⚙️ **Trabajos Activos:**")
            for j in active:
                pu = snap.per_job.get(j.job_id)
                res_txt = f" · `{pu.cpu_pct:.0f}% CPU · {human_size(pu.ram_bytes)}`" if pu else ""
                lines.append(
                    f"• `{j.job_id}` (`{safe_code(j.user_label, 28)}`): `{safe_code(j.stage, 36)}`{res_txt}"
                )

        await safe_edit_text(wait, "\n".join(lines), disable_web_page_preview=True)

    @app.on_message(filters.command("usage"))
    async def cmd_usage(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        rep = await db.get_resource_report(limit=5)
        if rep.total_measured == 0:
            await message.reply_text("📊 Aún no hay trabajos medidos en la base de datos.")
            return

        rec_ram, rec_cpu, rec_disk = recommended_panel_specs(
            rep.max_ram_bytes, rep.max_cpu_pct, rep.max_disk_bytes
        )
        lines = [
            "📈 **Consumo Real de Recursos por Video (/usage)**",
            f"`{DIVIDER}`",
            f"├ **Trabajos medidos:** `{rep.total_measured}`",
            f"├ **RAM Pico / Media:** `{human_size(rep.max_ram_bytes)}` / `{human_size(rep.avg_ram_bytes)}`",
            f"├ **CPU Pico / Media:** `{rep.max_cpu_pct:.1f}%` / `{rep.avg_cpu_pct:.1f}%`",
            f"├ **Disco Pico / Media:** `{human_size(rep.max_disk_bytes)}` / `{human_size(rep.avg_disk_bytes)}`",
            f"└ **Sugerencia Pelican:** `{rec_ram:.1f} GiB RAM · {rec_cpu}% CPU · {rec_disk:.0f} GiB Disco`\n",
            "🕒 **Últimos Trabajos:**",
        ]
        for item in rep.recent:
            lines.append(
                f"• `{safe_code(item.filename, 28)}` (`{safe_code(item.codec, 12)}/{safe_code(item.resolution, 16)}`): "
                f"`{human_size(item.peak_ram_bytes)} RAM · {item.peak_cpu_pct:.0f}% CPU · {human_duration(item.elapsed_sec)}`"
            )
        await safe_reply_text(message, "\n".join(lines), disable_web_page_preview=True)

    @app.on_message(filters.command("logs"))
    async def cmd_logs(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        log_path = config.data_dir / "bot.log"
        args = (message.text or "").split()[1:]
        if args and args[0].lower() in {"file", "txt", "doc", "archivo"}:
            if not log_path.is_file():
                await message.reply_text("📄 El archivo `bot.log` aún no existe.")
                return
            await message.reply_document(str(log_path), caption="📄 Registro completo `data/bot.log`")
            return

        errors_only = bool(args and args[0].lower() in {"err", "error", "errors", "errores"})
        tail = read_last_log_lines(log_path, lines=35, errors_only=errors_only)
        safe_tail = tail[-3400:].replace("```", "'''")
        label = "Últimos Errores/Avisos" if errors_only else "Últimas 35 Líneas"
        await safe_reply_text(
            message,
            f"📜 **{label} (`data/bot.log`)**\n```\n{safe_tail}\n```\n"
            "*(Usa `/logs file` para descargar el archivo o `/logs err` para filtrar errores.)*",
        )

    @app.on_message(filters.command("audit"))
    async def cmd_audit(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        if module_auditor is None:
            await message.reply_text("⚠️ El auditor de módulos no está inicializado.")
            return
        wait = await message.reply_text("🧪 **Ejecutando auditoría completa de módulos y plugins...**")
        report = await module_auditor.run_full_audit(trigger="manual")
        await safe_edit_text(wait, format_audit_report(report), disable_web_page_preview=True)

    @app.on_message(filters.command("update"))
    async def cmd_update(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        raw_parts = (message.text or "").split(None, 1)
        custom_note = raw_parts[1].strip() if len(raw_parts) >= 2 else ""
        wait = await message.reply_text("🔄 **Descargando última versión desde GitHub...**")
        repo_root = Path.cwd()
        ok, msg, changed, summary = await pull_from_github_detailed(
            repo_root,
            app_dir=config.base_dir,
            custom_note=custom_note,
        )
        if not ok:
            await safe_edit_text(wait, f"❌ **Error actualizando:**\n`{safe_code(msg, 300)}`")
            return
        if not changed:
            await safe_edit_text(wait, f"✅ {safe_code(msg, 300)}")
            return

        await safe_edit_text(
            wait,
            f"✅ {safe_code(msg, 240)}\n\n🧪 **Validando sintaxis e imports antes de reiniciar...**",
        )
        valid, errs = await pre_restart_validate(config.base_dir)
        if not valid:
            await safe_edit_text(
                wait,
                "⚠️ **Actualización descargada pero falló validación pre-reinicio:**\n"
                + "\n".join(f"• `{safe_code(e, 140)}`" for e in errs[:6]),
            )
            return

        await db.set_setting("pending_post_update_audit", "1")
        if summary:
            await db.set_setting("pending_update_channel_notice", summary)
        await safe_edit_text(wait, f"🚀 {safe_code(msg, 240)}\n\n♻️ **Validación OK. Reiniciando bot ahora...**")
        if on_restart_requested is not None:
            await asyncio.sleep(0.8)
            await on_restart_requested()

    @app.on_message(filters.command(["restart", "reiniciar"]))
    async def cmd_restart(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        args = [a.strip().lower() for a in (message.text or "").split()[1:]]
        force = any(a in {"force", "forzar", "-f", "ahora", "now", "yes", "si", "sí"} for a in args)
        await _trigger_restart_flow(message, force=force, edit_target=False)

    @app.on_message(filters.command("proxy"))
    async def cmd_proxy(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        raw_text = (message.text or "").strip()
        parts = raw_text.split(None, 2)
        sub = parts[1].lower() if len(parts) >= 2 else ""
        arg = parts[2].strip() if len(parts) >= 3 else ""

        if not sub or sub in {"status", "estado", "list"}:
            summary = net_guard.get_net_guard().proxy_status_summary()
            if not summary["enabled"]:
                await safe_reply_text(
                    message,
                    "🌐 **Pool de Proxies Web: OFF** *(conexión directa)*\n"
                    f"`{DIVIDER}`\n"
                    "• `/proxy add http://user:pass@ip:puerto`\n"
                    "• `/proxy set socks5://ip:1080,http://ip2:8080`\n"
                    "• `/proxy test` · `/proxy off`\n"
                    "*(Solo proxies web HTTP/HTTPS/SOCKS5; los enlaces `t.me/webproxy` son MTProto de Telegram y no aplican.)*",
                )
                return
            lines = [
                f"🌐 **Pool de Proxies Web ({summary['count']} configurado/s)**",
                f"`{DIVIDER}`",
            ]
            for idx, item in enumerate(summary["proxies"], start=1):
                mark = "🟢" if item["is_active"] else ("⏸️" if item["in_cooldown"] else "⚪")
                lines.append(
                    f"{mark} `#{idx}` `{safe_code(item['masked'], 64)}` *(fallos: {item['failures']})*"
                )
            lines.append("\n*(Usa `/proxy test`, `/proxy add <url>`, `/proxy off`)*")
            await safe_reply_text(message, "\n".join(lines), disable_web_page_preview=True)
            return

        if sub in {"off", "clear", "disable", "desactivar", "borrar"}:
            net_guard.clear_proxies()
            await db.set_setting("web_proxy_pool", "")
            clear_failed_dns_cache()
            await safe_reply_text(message, "🔌 **Proxies web desactivados.** Volviendo a conexión directa.")
            return

        if sub in {"test", "probar", "check"}:
            target = arg or (net_guard.get_active_proxy() or "")
            if not target:
                await safe_reply_text(message, "ℹ️ No hay ningún proxy configurado. Usa `/proxy add <url>`.")
                return
            try:
                valid = net_guard.validate_proxy_url(target)
            except ValueError as exc:
                await safe_reply_text(message, f"⚠️ **Proxy inválido:** `{safe_code(exc, 260)}`")
                return
            wait = await safe_reply_text(
                message,
                f"🧪 **Probando proxy `{safe_code(net_guard.mask_proxy_url(valid), 64)}`...**",
            )
            ok, latency_ms, detail = await net_guard.test_proxy_connectivity(valid)
            icon = "✅" if ok else "❌"
            await safe_edit_text(
                wait,
                f"{icon} **Prueba de proxy:** `{safe_code(net_guard.mask_proxy_url(valid), 64)}`\n"
                f"├ **Estado:** `{'Conectado' if ok else 'Error'}`\n"
                f"├ **Latencia:** `{latency_ms} ms`\n"
                f"└ **Detalle:** `{safe_code(detail, 140)}`",
            )
            return

        if sub in {"set", "add"}:
            if not arg:
                await safe_reply_text(message, f"Uso: `/proxy {sub} http://user:pass@ip:puerto`")
                return
            try:
                if sub == "add":
                    existing = net_guard.get_net_guard().list_proxies()
                    new_items = net_guard.parse_proxy_list(arg)
                    combined = list(dict.fromkeys([*existing, *new_items]))
                    configured = net_guard.configure_proxies(combined)
                else:
                    configured = net_guard.configure_proxies(arg)
            except ValueError as exc:
                await safe_reply_text(message, f"⚠️ **Proxy inválido:** `{safe_code(exc, 260)}`")
                return
            await db.set_setting("web_proxy_pool", ",".join(configured))
            clear_failed_dns_cache()
            masked_list = ", ".join(net_guard.mask_proxy_url(p) for p in configured[:5])
            await safe_reply_text(
                message,
                f"✅ **Proxies actualizados ({len(configured)}):** `{safe_code(masked_list, 180)}`",
                disable_web_page_preview=True,
            )
            return

        await safe_reply_text(
            message,
            "Uso de `/proxy`: `/proxy`, `/proxy add <url>`, `/proxy set <urls>`, `/proxy test`, `/proxy off`.",
        )

    @app.on_message(filters.command("users"))
    async def cmd_users(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        users = await db.list_users()
        lines = [f"👥 **Usuarios en Lista Blanca ({len(users)})**", f"`{DIVIDER}`"]
        for u in users[:40]:
            uname = f"@{safe_code(u.username, 32)}" if u.username else "sin alias"
            tag = " *(Dueño)*" if u.user_id == config.owner_id else ""
            lines.append(f"• `{u.user_id}` ({uname}){tag}")
        await safe_reply_text(message, "\n".join(lines))

    @app.on_message(filters.command("adduser"))
    async def cmd_adduser(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        parts = (message.text or "").split()
        target_id: int | None = None
        username = ""
        if len(parts) >= 2 and parts[1].lstrip("-").isdigit():
            target_id = int(parts[1])
            if len(parts) >= 3:
                username = parts[2]
        elif message.reply_to_message and message.reply_to_message.from_user:
            target_id = message.reply_to_message.from_user.id
            username = message.reply_to_message.from_user.username or ""

        if not target_id:
            await message.reply_text("Uso: `/adduser <ID>` o responde al mensaje de un usuario.")
            return
        await db.add_user(target_id, added_by=config.owner_id, username=username)
        await message.reply_text(f"✅ Usuario `{target_id}` autorizado correctamente.")

    @app.on_message(filters.command("deluser"))
    async def cmd_deluser(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        parts = (message.text or "").split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            await message.reply_text("Uso: `/deluser <ID>`")
            return
        uid = int(parts[1])
        if uid == config.owner_id:
            await message.reply_text("⚠️ No puedes eliminar al dueño principal.")
            return
        removed = await db.remove_user(uid)
        await message.reply_text(
            f"🗑️ Usuario `{uid}` eliminado." if removed else f"ℹ️ El usuario `{uid}` no estaba en la lista."
        )

    @app.on_message(filters.command("purge"))
    async def cmd_purge(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        removed = queue_mgr.purge_temps()
        await message.reply_text(f"🧹 **Limpieza completada:** `{removed}` archivos/carpetas temporales eliminados.")

    @app.on_message(filters.command("cancelall"))
    async def cmd_cancelall(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        cnt = await queue_mgr.cancel_all()
        await message.reply_text(f"🛑 Se enviaron señales de cancelación a `{cnt}` trabajos.")

    @app.on_message(filters.command("setdump"))
    async def cmd_setdump(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        parts = (message.text or "").split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            await message.reply_text("Uso: `/setdump <chat_id>` (ej. `-1001234567890`, o `0` para desactivar).")
            return
        cid = int(parts[1])
        await db.set_setting("dump_chat_id", str(cid))
        config.dump_chat_id = cid
        await message.reply_text(
            f"✅ Canal puente configurado en `{cid}`." if cid != 0 else "🔌 Canal puente desactivado."
        )

    @app.on_message(filters.command("login"))
    async def cmd_login(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        await user_session.begin_login()
        await message.reply_text(
            "🔐 **Vincular Cuenta de Telegram (Opcional · Premium 4 GB)**\n"
            f"`{DIVIDER}`\n"
            "Envíame ahora tu **número de teléfono** con prefijo internacional\n"
            "(ejemplo: `+5215512345678`).\n\n"
            "*(Usa `/cancellogin` en cualquier momento para cancelar.)*"
        )

    @app.on_message(filters.command("cancellogin"))
    async def cmd_cancellogin(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        await user_session.cancel_login()
        await message.reply_text("🔌 Inicio de sesión cancelado.")

    @app.on_message(filters.command("logout"))
    async def cmd_logout(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        await user_session.cancel_login()
        await user_session.stop()
        await db.set_setting("user_session_string", "")
        await message.reply_text("🔌 Cuenta de Telegram desvinculada y sesión eliminada.")

    @app.on_message(filters.private & filters.text & ~filters.regex(r"^/"), group=-1)
    async def handle_login_steps(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        if not user_session.login_in_progress:
            return
        text = (message.text or "").strip()
        if not text:
            return

        stage = user_session.current_stage
        try:
            if stage == "phone":
                reply = await user_session.submit_phone(text)
                await safe_reply_text(message, reply)
            elif stage == "code":
                with contextlib.suppress(Exception):
                    await message.delete()
                done, reply, session_str = await user_session.submit_code(text)
                if done and session_str:
                    await db.set_setting("user_session_string", session_str)
                await safe_reply_text(message, reply)
            elif stage == "password":
                with contextlib.suppress(Exception):
                    await message.delete()
                reply, session_str = await user_session.submit_password(text)
                await db.set_setting("user_session_string", session_str)
                await safe_reply_text(message, reply)
        except Exception as exc:
            await safe_reply_text(message, f"⚠️ **Error en `/login`:** `{safe_code(exc, 200)}`")
        message.stop_propagation()

    @app.on_callback_query(filters.regex(r"^adm:"))
    async def cb_admin(_client: Client, query: CallbackQuery) -> None:
        if not await _is_owner(query):
            await query.answer("Solo el administrador puede usar este panel.", show_alert=True)
            return

        action = (query.data or "").split(":", 1)[1]
        if action == "access":
            cur = await db.get_setting("access_mode", "private")
            nxt = "public" if cur == "private" else "private"
            await db.set_setting("access_mode", nxt)
        elif action == "jobs":
            await db.set_setting("max_concurrent_jobs", "1")
            queue_mgr.concurrency_limit = 1
            await query.answer("Modo estricto activo: 1 trabajo a la vez (sin paralelo).", show_alert=False)
        elif action == "threads":
            cur = int(await db.get_setting("max_threads", str(config.max_cpu_threads)))
            nxt = 1 if cur >= config.max_cpu_threads else cur + 1
            await db.set_setting("max_threads", str(nxt))
            config.max_cpu_threads = nxt
        elif action == "uploader":
            order = ["gofile", "buzzheavier", "direct_http", "split"]
            cur = await db.get_setting("large_file_uploader", config.large_file_uploader)
            idx = (order.index(cur) + 1) % len(order) if cur in order else 0
            await db.set_setting("large_file_uploader", order[idx])
        elif action == "alerts":
            cur = await db.get_setting("error_alerts", "1")
            await db.set_setting("error_alerts", "0" if cur == "1" else "1")
        elif action == "purge":
            cnt = queue_mgr.purge_temps()
            await query.answer(f"Purgados {cnt} elementos temporales.", show_alert=False)
        elif action == "audit":
            if module_auditor is None:
                await query.answer("Auditor no disponible.", show_alert=True)
                return
            await query.answer("Auditando módulos...")
            rep = await module_auditor.run_full_audit(trigger="manual")
            await safe_reply_text(query.message, format_audit_report(rep), disable_web_page_preview=True)
            return
        elif action == "pw_install":
            await query.answer("Instalando Playwright fuera de /tmp...", show_alert=False)
            status_msg = await safe_reply_text(
                query.message,
                "🌐 **Instalando Playwright + Chromium Headless fuera de `/tmp`...**\n"
                "Usando disco persistente del contenedor (`PLAYWRIGHT_BROWSERS_PATH` + `TMPDIR`)...",
            )
            ok, msg = await asyncio.to_thread(ensure_playwright_chromium, config.bin_dir)
            await safe_edit_text(
                status_msg,
                f"{'✅' if ok else '❌'} **Playwright / Chromium:**\n`{safe_code(msg, 300)}`",
            )
            return
        elif action == "live":
            await query.answer("Consultando telemetría en vivo...")
            await cmd_live(_client, query.message)
            return
        elif action == "update":
            await query.answer("Ejecutando /update...", show_alert=False)
            await cmd_update(_client, query.message)
            return
        elif action == "restart":
            await query.answer()
            await _trigger_restart_flow(query.message, force=False, edit_target=False)
            return
        elif action.startswith("restart_confirm:"):
            token = action.split(":", 1)[1].strip()
            _prune_restart_tokens()
            if token not in pending_restart_tokens:
                await query.answer("Confirmación expirada o ya usada.", show_alert=True)
                return
            pending_restart_tokens.pop(token, None)
            await query.answer("Reiniciando bot...")
            await _trigger_restart_flow(query.message, force=True, edit_target=True)
            return
        elif action.startswith("restart_cancel:"):
            token = action.split(":", 1)[1].strip()
            pending_restart_tokens.pop(token, None)
            await query.answer("Reinicio cancelado.")
            with contextlib.suppress(Exception):
                await safe_edit_text(query.message, "❎ **Reinicio cancelado.** La cola continúa normalmente.")
            return

        text, kb = await _render_admin_panel()
        with contextlib.suppress(Exception):
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
        await query.answer()
