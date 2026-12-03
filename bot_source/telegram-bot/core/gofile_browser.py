"""Respaldo de GoFile con Chromium: abre gofile.io/d/<id> y captura la respuesta real de /contents.

GoFile calcula el ``X-Website-Token`` en JavaScript con una sal que rota. Si ninguna sal conocida
funciona, se deja que sea la propia página quien firme la petición y se lee su respuesta, de modo
que este camino no depende de ninguna sal ni fórmula.

Limitación: solo devuelve el nivel superior de la carpeta (las subcarpetas requieren interacción).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from core import net_guard
from core.error_classify import HostLinkError
from core.ffmpeg_bootstrap import (
    _disk_base_dir,
    _register_local_site_packages,
    build_disk_safe_env,
    ensure_playwright_chromium,
    find_missing_shared_libs,
    find_playwright_chromium_executable,
)
from core.web_sniffer import is_playwright_available

logger = logging.getLogger("hydrocompress.gofile_browser")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_BLOCKED_RESOURCES = frozenset({"image", "media", "font"})

ContextSetup = Callable[[Any], Awaitable[None]]


class GofileBrowserError(HostLinkError):
    """No se pudo obtener el listado de GoFile mediante el navegador."""


async def fetch_gofile_contents_via_browser(
    content_id: str,
    bin_dir: Path | None = None,
    timeout_sec: float = 35.0,
    *,
    _setup_context: ContextSetup | None = None,
) -> tuple[dict[str, Any], str]:
    """Devuelve (``data`` de /contents, accountToken de la sesión del navegador)."""
    safe_env = build_disk_safe_env(bin_dir)
    _register_local_site_packages(_disk_base_dir(bin_dir))

    exe = find_playwright_chromium_executable(bin_dir)
    if not is_playwright_available() or exe is None or bool(find_missing_shared_libs(exe, safe_env)):
        ok, msg = await asyncio.to_thread(ensure_playwright_chromium, bin_dir)
        if not ok:
            raise GofileBrowserError(f"Playwright/Chromium no disponible para resolver GoFile: {msg}")
        safe_env = build_disk_safe_env(bin_dir)
        exe = find_playwright_chromium_executable(bin_dir)
    if safe_env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = safe_env["LD_LIBRARY_PATH"]

    from playwright.async_api import async_playwright

    page_url = f"https://gofile.io/d/{content_id}"
    captured: dict[str, Any] = {}
    done = asyncio.Event()
    tasks: set[asyncio.Task[Any]] = set()

    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "env": safe_env,
        "args": [
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--mute-audio",
            "--disable-blink-features=AutomationControlled",
        ],
    }
    if exe is not None and os.path.exists(exe):
        launch_kwargs["executable_path"] = str(exe)
    pw_proxy = net_guard.playwright_proxy_config(net_guard.get_active_proxy(page_url))
    if pw_proxy is not None:
        launch_kwargs["proxy"] = pw_proxy

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(**launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise GofileBrowserError(f"No se pudo lanzar Chromium para GoFile: {str(exc)[-240:]}") from exc
        try:
            ctx = await browser.new_context(
                user_agent=_UA,
                locale="en-US",
                viewport={"width": 1280, "height": 720},
                ignore_https_errors=True,
            )

            async def _block_heavy(route: Any) -> None:
                if route.request.resource_type in _BLOCKED_RESOURCES:
                    await route.abort()
                else:
                    await route.continue_()

            await ctx.route("**/*", _block_heavy)
            if _setup_context is not None:
                await _setup_context(ctx)
            page = await ctx.new_page()

            async def _on_response(resp: Any) -> None:
                try:
                    if resp.request.method != "GET" or f"/contents/{content_id}" not in str(resp.url):
                        return
                    body = await resp.json()
                except Exception:  # noqa: BLE001 - respuestas no JSON o cerradas
                    return
                if isinstance(body, dict) and body.get("status") == "ok" and isinstance(body.get("data"), dict):
                    captured["data"] = body["data"]
                    done.set()

            def _spawn(resp: Any) -> None:
                t = asyncio.create_task(_on_response(resp))
                tasks.add(t)
                t.add_done_callback(tasks.discard)

            page.on("response", _spawn)
            try:
                await page.goto(page_url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
            except Exception as exc:  # noqa: BLE001
                logger.debug("GoFile navegador: goto falló (%s); se espera igualmente la respuesta.", exc)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(done.wait(), timeout=timeout_sec)

            token = ""
            for ck in await ctx.cookies():
                if ck.get("name") == "accountToken" and "gofile" in str(ck.get("domain", "")):
                    token = str(ck.get("value") or "")
                    break
            if not token:
                with contextlib.suppress(Exception):
                    token = str(await page.evaluate("() => localStorage.getItem('accountToken') || ''") or "")
        finally:
            with contextlib.suppress(Exception):
                await browser.close()

    if "data" not in captured:
        raise GofileBrowserError("GoFile no devolvió el contenido ni siquiera desde el navegador (enlace caído o bloqueado).")
    if not token:
        raise GofileBrowserError("No se pudo leer la sesión de invitado de GoFile desde el navegador.")
    return captured["data"], token
