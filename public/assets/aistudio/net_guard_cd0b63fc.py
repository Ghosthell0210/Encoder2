"""Coordinador anti-bloqueos por dominio, caché de cookies de sesión y pool/rotación de proxies."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import logging
import random
import time
from typing import Any
from urllib.parse import urlparse, urlunparse

import aiohttp

from core.ffmpeg_bootstrap import has_curl_cffi

logger = logging.getLogger("hydrocompress.net_guard")

_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks5", "socks5h"})
_TWO_PART_TLDS = frozenset({
    "co.uk",
    "com.br",
    "com.mx",
    "com.ar",
    "com.es",
    "org.uk",
    "net.au",
    "com.au",
    "co.jp",
})


def normalize_domain_key(url_or_host: str) -> str:
    """Devuelve la clave raíz de dominio (ej. 'https://old.donghualife.com/...' -> 'donghualife.com')."""
    raw = (url_or_host or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        host = (urlparse(raw).hostname or "").strip().rstrip(".").lower()
    else:
        host = raw.split("/", 1)[0].split(":", 1)[0].strip().rstrip(".").lower()
    if not host:
        return ""
    if host.replace(".", "").isdigit() or ":" in host:
        return host
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    if ".".join(parts[-2:]) in _TWO_PART_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_mtproto_proxy_url(raw_url: str) -> bool:
    """Detecta enlaces MTProto exclusivos de Telegram (tg://proxy, t.me/webproxy, t.me/proxy)."""
    clean = (raw_url or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if low.startswith(("tg://", "tg:")):
        return True
    parsed = urlparse(clean if "://" in clean else f"https://{clean}")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    query = (parsed.query or "").lower()
    if host in {"t.me", "telegram.me", "telegram.dog"} and any(
        seg in path for seg in ("/proxy", "/webproxy", "/socks")
    ):
        return True
    if "secret=" in query and "server=" in query:
        return True
    return False


def validate_proxy_url(raw_url: str) -> str:
    """Valida y normaliza una URL de proxy (http, https, socks4, socks5, socks5h)."""
    clean = (raw_url or "").strip()
    if not clean:
        raise ValueError("URL de proxy vacía.")
    if any(ch.isspace() for ch in clean) or any(ord(ch) < 32 for ch in clean):
        raise ValueError("La URL del proxy contiene espacios o caracteres de control no válidos.")
    if is_mtproto_proxy_url(clean):
        raise ValueError(
            "Ese enlace es un proxy MTProto exclusivo de Telegram (t.me/webproxy o tg://proxy) "
            "y no sirve para descargar páginas web ni videos. Usa un proxy http://, https://, socks5:// o socks5h://."
        )
    if "://" not in clean:
        clean = f"http://{clean}"
    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_PROXY_SCHEMES:
        raise ValueError(f"Esquema de proxy no soportado ({scheme}). Usa http, https, socks5 o socks5h.")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("El proxy debe incluir un host o IP válida.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Puerto de proxy inválido.") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("El puerto del proxy debe estar entre 1 y 65535.")
    if port is None:
        default_port = 1080 if scheme.startswith("socks") else (443 if scheme == "https" else 8080)
        userinfo = ""
        if parsed.username is not None:
            userinfo = parsed.username
            if parsed.password is not None:
                userinfo += f":{parsed.password}"
            userinfo += "@"
        host_fmt = f"[{host}]" if ":" in host else host
        return urlunparse((scheme, f"{userinfo}{host_fmt}:{default_port}", "", "", "", ""))
    return urlunparse((scheme, parsed.netloc, "", "", "", ""))


def mask_proxy_url(proxy_url: str) -> str:
    """Enmascara credenciales de un proxy para logs y mensajes de Telegram sin exponer contraseñas."""
    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        host = parsed.hostname or ""
        if not host:
            return "[proxy-invalido]"
        port = parsed.port
        host_fmt = f"[{host}]" if ":" in host else host
        host_port = f"{host_fmt}:{port}" if port else host_fmt
        scheme = (parsed.scheme or "http").lower()
        if parsed.username is not None or parsed.password is not None:
            user = parsed.username or "user"
            return f"{scheme}://{user}:***@{host_port}"
        return f"{scheme}://{host_port}"
    except Exception:
        return "[proxy]"


def parse_proxy_list(raw: str | Iterable[str]) -> list[str]:
    """Convierte texto o lista de proxies separados por coma, espacio o salto de línea en URLs válidas."""
    tokens: list[str] = []
    if isinstance(raw, str):
        for line in raw.replace(",", "\n").splitlines():
            for part in line.split():
                t = part.strip()
                if t:
                    tokens.append(t)
    else:
        for item in raw:
            s = str(item or "").strip()
            if s:
                tokens.append(s)

    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        val = validate_proxy_url(tok)
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def playwright_proxy_config(proxy_url: str | None) -> dict[str, str] | None:
    """Convierte una URL de proxy en la configuración dict esperada por Playwright Chromium."""
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    host = parsed.hostname or ""
    if not host:
        return None
    scheme = (parsed.scheme or "http").lower()
    if scheme == "socks5h":
        scheme = "socks5"
    port = parsed.port
    host_fmt = f"[{host}]" if ":" in host else host
    server = f"{scheme}://{host_fmt}:{port}" if port else f"{scheme}://{host_fmt}"
    cfg: dict[str, str] = {"server": server}
    if parsed.username is not None:
        cfg["username"] = parsed.username
    if parsed.password is not None:
        cfg["password"] = parsed.password
    return cfg


@dataclass(slots=True)
class _DomainState:
    last_request_ts: float = 0.0
    blocked_until: float = 0.0
    fail_streak: int = 0
    cookies: dict[str, dict[str, Any]] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class NetGuard:
    """Controlador de ritmo por dominio, cookies de sesión, cooldown anti-bloqueo y pool de proxies."""

    def __init__(
        self,
        *,
        min_delay_sec: float = 2.5,
        jitter_max_sec: float = 0.7,
        base_backoff_sec: float = 4.0,
        max_backoff_sec: float = 45.0,
        proxy_cooldown_sec: float = 120.0,
    ) -> None:
        self.min_delay_sec = max(0.0, float(min_delay_sec))
        self.jitter_max_sec = max(0.0, float(jitter_max_sec))
        self.base_backoff_sec = max(0.5, float(base_backoff_sec))
        self.max_backoff_sec = max(self.base_backoff_sec, float(max_backoff_sec))
        self.proxy_cooldown_sec = max(5.0, float(proxy_cooldown_sec))

        self._domains: dict[str, _DomainState] = {}
        self._proxies: list[str] = []
        self._proxy_idx: int = 0
        self._proxy_cooldowns: dict[str, float] = {}
        self._proxy_failures: dict[str, int] = {}

    def _get_domain_state(self, url_or_host: str) -> _DomainState | None:
        key = normalize_domain_key(url_or_host)
        if not key:
            return None
        st = self._domains.get(key)
        if st is None:
            st = _DomainState()
            self._domains[key] = st
        return st

    def configure_limits(
        self,
        *,
        min_delay_sec: float | None = None,
        max_backoff_sec: float | None = None,
    ) -> None:
        if min_delay_sec is not None:
            self.min_delay_sec = max(0.0, float(min_delay_sec))
        if max_backoff_sec is not None:
            self.max_backoff_sec = max(1.0, float(max_backoff_sec))

    def configure_proxies(self, raw_proxies: str | Iterable[str]) -> list[str]:
        proxies = parse_proxy_list(raw_proxies)
        self._proxies = proxies
        self._proxy_idx = 0
        self._proxy_cooldowns.clear()
        self._proxy_failures.clear()
        return list(proxies)

    def clear_proxies(self) -> None:
        self._proxies.clear()
        self._proxy_idx = 0
        self._proxy_cooldowns.clear()
        self._proxy_failures.clear()

    def list_proxies(self) -> list[str]:
        return list(self._proxies)

    def get_active_proxy(self, _url: str = "") -> str | None:
        if not self._proxies:
            return None
        now = time.monotonic()
        total = len(self._proxies)
        for offset in range(total):
            idx = (self._proxy_idx + offset) % total
            cand = self._proxies[idx]
            cd_until = self._proxy_cooldowns.get(cand, 0.0)
            if now >= cd_until:
                self._proxy_idx = idx
                return cand
        # Si todos están en enfriamiento, devuelve el que expira más pronto
        best_idx = min(range(total), key=lambda i: self._proxy_cooldowns.get(self._proxies[i], 0.0))
        self._proxy_idx = best_idx
        return self._proxies[best_idx]

    def rotate_proxy(self, failed_proxy: str | None = None, reason: str = "") -> str | None:
        if not self._proxies:
            return None
        now = time.monotonic()
        target = failed_proxy or self.get_active_proxy()
        if target and target in self._proxies:
            self._proxy_failures[target] = self._proxy_failures.get(target, 0) + 1
            if len(self._proxies) > 1:
                self._proxy_cooldowns[target] = now + self.proxy_cooldown_sec
        if len(self._proxies) > 1:
            self._proxy_idx = (self._proxy_idx + 1) % len(self._proxies)
        nxt = self.get_active_proxy()
        if target or nxt:
            logger.warning(
                "Rotando proxy (%s) -> actual: %s%s",
                mask_proxy_url(target or "") or "N/D",
                mask_proxy_url(nxt or "") or "ninguno",
                f" | motivo: {reason[:80]}" if reason else "",
            )
        return nxt

    def proxy_status_summary(self) -> dict[str, Any]:
        active = self.get_active_proxy()
        return {
            "enabled": bool(self._proxies),
            "count": len(self._proxies),
            "active_masked": mask_proxy_url(active) if active else "",
            "proxies": [
                {
                    "masked": mask_proxy_url(p),
                    "failures": self._proxy_failures.get(p, 0),
                    "in_cooldown": time.monotonic() < self._proxy_cooldowns.get(p, 0.0),
                    "is_active": p == active,
                }
                for p in self._proxies
            ],
        }

    async def acquire_domain_slot(
        self,
        url: str,
        *,
        min_delay_override: float | None = None,
    ) -> float:
        """Serializa y espacia accesos al mismo dominio respetando pausas y cooldowns activos."""
        st = self._get_domain_state(url)
        if st is None:
            return 0.0
        base_delay = self.min_delay_sec if min_delay_override is None else max(0.0, float(min_delay_override))
        waited = 0.0
        async with st.lock:
            now = time.monotonic()
            target_ts = now
            if st.last_request_ts > 0.0 and base_delay > 0.0:
                jitter = random.uniform(0.0, self.jitter_max_sec) if self.jitter_max_sec > 0.0 else 0.0
                target_ts = max(target_ts, st.last_request_ts + base_delay + jitter)
            if st.blocked_until > target_ts:
                target_ts = st.blocked_until
            wait_sec = target_ts - now
            if wait_sec > 0.001:
                await asyncio.sleep(wait_sec)
                waited = wait_sec
            st.last_request_ts = time.monotonic()
        return waited

    def report_domain_success(self, url: str) -> None:
        st = self._get_domain_state(url)
        if st is None:
            return
        st.fail_streak = 0
        st.blocked_until = 0.0

    def report_domain_block(
        self,
        url: str,
        *,
        status_code: int | None = None,
        reason: str = "",
        retry_after_sec: float | None = None,
    ) -> float:
        """Registra bloqueo/límite (403/429/503/Cloudflare) aplicando backoff exponencial."""
        st = self._get_domain_state(url)
        if st is None:
            return 0.0
        st.fail_streak += 1
        backoff = min(self.max_backoff_sec, self.base_backoff_sec * (2 ** (st.fail_streak - 1)))
        if retry_after_sec is not None and retry_after_sec > 0:
            backoff = max(backoff, min(self.max_backoff_sec, float(retry_after_sec)))
        st.blocked_until = max(st.blocked_until, time.monotonic() + backoff)
        dom = normalize_domain_key(url)
        logger.warning(
            "Anti-bloqueo activo para %s (http=%s, racha=%d, espera=%.1fs)%s",
            dom,
            status_code if status_code is not None else "-",
            st.fail_streak,
            backoff,
            f": {reason[:80]}" if reason else "",
        )
        return backoff

    def get_domain_cooldown_remaining(self, url: str) -> float:
        st = self._get_domain_state(url)
        if st is None:
            return 0.0
        return max(0.0, st.blocked_until - time.monotonic())

    def update_cookies(
        self,
        url: str,
        cookies: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None,
    ) -> None:
        """Guarda cookies válidas en la sesión compartida del dominio."""
        st = self._get_domain_state(url)
        if st is None or not cookies:
            return
        parsed = urlparse(url)
        default_domain = (parsed.hostname or normalize_domain_key(url)).lower()
        if isinstance(cookies, Mapping):
            for name, value in cookies.items():
                cname = str(name or "").strip()
                if not cname or value is None:
                    continue
                st.cookies[cname] = {
                    "name": cname,
                    "value": str(value),
                    "domain": default_domain,
                    "path": "/",
                }
            return
        for item in cookies:
            if not isinstance(item, Mapping):
                continue
            cname = str(item.get("name") or "").strip()
            cval = item.get("value")
            if not cname or cval is None:
                continue
            st.cookies[cname] = {
                "name": cname,
                "value": str(cval),
                "domain": str(item.get("domain") or default_domain),
                "path": str(item.get("path") or "/"),
                "secure": bool(item.get("secure", False)),
                "expires": int(float(item.get("expires") or 0)),
            }

    def get_cookies_for_url(self, url: str) -> dict[str, str]:
        st = self._get_domain_state(url)
        if st is None:
            return {}
        return {name: str(meta.get("value") or "") for name, meta in st.cookies.items() if name}

    def get_cookie_list_for_url(self, url: str) -> list[dict[str, Any]]:
        st = self._get_domain_state(url)
        if st is None:
            return []
        return [dict(meta) for meta in st.cookies.values()]

    def reset_state(self) -> None:
        self._domains.clear()
        self._proxies.clear()
        self._proxy_idx = 0
        self._proxy_cooldowns.clear()
        self._proxy_failures.clear()


_NET_GUARD = NetGuard()


def get_net_guard() -> NetGuard:
    return _NET_GUARD


def configure_proxies(raw_proxies: str | Iterable[str]) -> list[str]:
    return _NET_GUARD.configure_proxies(raw_proxies)


def clear_proxies() -> None:
    _NET_GUARD.clear_proxies()


def get_active_proxy(url: str = "") -> str | None:
    return _NET_GUARD.get_active_proxy(url)


def rotate_proxy(failed_proxy: str | None = None, reason: str = "") -> str | None:
    return _NET_GUARD.rotate_proxy(failed_proxy=failed_proxy, reason=reason)


async def acquire_domain_slot(url: str, *, min_delay_override: float | None = None) -> float:
    return await _NET_GUARD.acquire_domain_slot(url, min_delay_override=min_delay_override)


def report_domain_success(url: str) -> None:
    _NET_GUARD.report_domain_success(url)


def report_domain_block(
    url: str,
    *,
    status_code: int | None = None,
    reason: str = "",
    retry_after_sec: float | None = None,
) -> float:
    return _NET_GUARD.report_domain_block(
        url,
        status_code=status_code,
        reason=reason,
        retry_after_sec=retry_after_sec,
    )


def update_cookies(
    url: str,
    cookies: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None,
) -> None:
    _NET_GUARD.update_cookies(url, cookies)


def get_cookies_for_url(url: str) -> dict[str, str]:
    return _NET_GUARD.get_cookies_for_url(url)


def get_cookie_list_for_url(url: str) -> list[dict[str, Any]]:
    return _NET_GUARD.get_cookie_list_for_url(url)


async def test_proxy_connectivity(proxy_url: str, timeout_sec: float = 8.0) -> tuple[bool, int, str]:
    """Prueba conectividad real de un proxy y devuelve (ok, latencia_ms, detalle_sanitizado)."""
    valid_proxy = validate_proxy_url(proxy_url)
    t0 = time.monotonic()
    test_url = "https://1.1.1.1/cdn-cgi/trace"
    try:
        if has_curl_cffi():
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=timeout_sec) as sess:
                resp = await sess.get(test_url, proxy=valid_proxy, allow_redirects=False)
                ms = int((time.monotonic() - t0) * 1000)
                if resp.status_code < 400:
                    return True, ms, f"HTTP {resp.status_code}"
                return False, ms, f"HTTP {resp.status_code}"

        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            async with sess.get(test_url, proxy=valid_proxy, allow_redirects=False) as resp:
                ms = int((time.monotonic() - t0) * 1000)
                if resp.status < 400:
                    return True, ms, f"HTTP {resp.status}"
                return False, ms, f"HTTP {resp.status}"
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        detail = str(exc).replace(valid_proxy, mask_proxy_url(valid_proxy))[:140]
        return False, ms, detail or type(exc).__name__
