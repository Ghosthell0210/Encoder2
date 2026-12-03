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


async def download_gofile_via_browser(
    page_url: str,
    dest_path: Path,
    item_id: str = "",
    bin_dir: Path | None = None,
    cancel_event: asyncio.Event | None = None,
    timeout_sec: float = 180.0,
) -> Path:
    """Descarga un archivo de GoFile usando Playwright Chromium con su sesión real y cookies activas."""
    from urllib.parse import unquote, urlparse

    parsed = urlparse(page_url)
    m = re.search(r"/d/([A-Za-z0-9_-]+)", parsed.path or "")
    if not m:
        raise GofileBrowserError("URL de GoFile no válida para descarga por navegador.")
    content_id = m.group(1)
    wanted_id = (item_id or unquote(parsed.fragment or "")).strip()

    safe_env = build_disk_safe_env(bin_dir)
    _register_local_site_packages(_disk_base_dir(bin_dir))
    exe = find_playwright_chromium_executable(bin_dir)
    if not is_playwright_available() or exe is None or bool(find_missing_shared_libs(exe, safe_env)):
        ok, msg = await asyncio.to_thread(ensure_playwright_chromium, bin_dir)
        if not ok:
            raise GofileBrowserError(f"Playwright/Chromium no disponible para descargar GoFile: {msg}")
        safe_env = build_disk_safe_env(bin_dir)
        exe = find_playwright_chromium_executable(bin_dir)
    if safe_env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = safe_env["LD_LIBRARY_PATH"]

    from playwright.async_api import async_playwright

    clean_page_url = f"https://gofile.io/d/{content_id}"
    captured: dict[str, Any] = {}
    contents_ready = asyncio.Event()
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
    pw_proxy = net_guard.playwright_proxy_config(net_guard.get_active_proxy(clean_page_url))
    if pw_proxy is not None:
        launch_kwargs["proxy"] = pw_proxy

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(**launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise GofileBrowserError(f"No se pudo lanzar Chromium para descargar GoFile: {str(exc)[-240:]}") from exc
        try:
            ctx = await browser.new_context(
                user_agent=_UA,
                locale="en-US",
                viewport={"width": 1280, "height": 720},
                ignore_https_errors=True,
                accept_downloads=True,
            )

            async def _block_heavy(route: Any) -> None:
                if route.request.resource_type in _BLOCKED_RESOURCES:
                    await route.abort()
                else:
                    await route.continue_()

            await ctx.route("**/*", _block_heavy)
            page = await ctx.new_page()

            async def _on_response(resp: Any) -> None:
                try:
                    if resp.request.method != "GET" or f"/contents/{content_id}" not in str(resp.url):
                        return
                    body = await resp.json()
                except Exception:  # noqa: BLE001
                    return
                if isinstance(body, dict) and body.get("status") == "ok" and isinstance(body.get("data"), dict):
                    captured["data"] = body["data"]
                    contents_ready.set()

            def _spawn(resp: Any) -> None:
                t = asyncio.create_task(_on_response(resp))
                tasks.add(t)
                t.add_done_callback(tasks.discard)

            page.on("response", _spawn)
            with contextlib.suppress(Exception):
                await page.goto(clean_page_url, wait_until="domcontentloaded", timeout=35_000)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(contents_ready.wait(), timeout=35.0)

            data = captured.get("data") or {}
            children = data.get("children") if isinstance(data, dict) else {}
            target_link = ""
            if isinstance(children, dict):
                for child in children.values():
                    if not isinstance(child, dict) or child.get("type") == "folder":
                        continue
                    link = str(child.get("link") or "")
                    if not link:
                        continue
                    if wanted_id and str(child.get("id") or "") == wanted_id:
                        target_link = link
                        break
                    if not target_link:
                        target_link = link

            if not target_link:
                raise GofileBrowserError("GoFile no devolvió un enlace descargable en el navegador.")
            if cancel_event and cancel_event.is_set():
                raise GofileBrowserError("Descarga cancelada por el usuario.")

            dl_timeout_ms = int(max(30.0, timeout_sec) * 1000)
            async with page.expect_download(timeout=dl_timeout_ms) as dl_info:
                await page.evaluate(
                    """(href) => {
                        const a = document.createElement('a');
                        a.href = href;
                        a.download = '';
                        a.rel = 'noopener';
                        document.body.appendChild(a);
                        a.click();
                        a.remove();
                    }""",
                    target_link,
                )
            download = await dl_info.value
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            await download.save_as(str(dest_path))
        finally:
            with contextlib.suppress(Exception):
                await browser.close()

    if not dest_path.is_file() or dest_path.stat().st_size == 0:
        dest_path.unlink(missing_ok=True)
        raise GofileBrowserError("Chromium no pudo guardar el archivo de GoFile.")
    head = dest_path.read_bytes()[:96].lstrip().lower()
    if head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml", b'{"status":"error')):
        dest_path.unlink(missing_ok=True)
        raise GofileBrowserError("GoFile devolvió HTML incluso desde el navegador Chromium.")
    return dest_path

