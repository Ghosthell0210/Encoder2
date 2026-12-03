"""Clasificador puro de errores de descarga basado en códigos HTTP y marcadores del proyecto."""

from __future__ import annotations

import asyncio
import re
import socket
from typing import Literal

ErrorCategory = Literal["dns", "antibot", "timeout", "no_players", "not_found", "other"]


class HostLinkError(RuntimeError):
    """Error controlado de un servidor de archivos (enlace expirado, cuota agotada, clave...)."""


_ANTIBOT_STATUS_RE = re.compile(
    r"(?:http(?:\s+error)?\s*[:=]?\s*(?:403|429|503)\b|"
    r"\b(?:403|429|503)\s+(?:forbidden|too many requests|service unavailable)\b|"
    r"status[_\s=:]*(?:403|429|503)\b)",
    re.IGNORECASE,
)

_NOT_FOUND_STATUS_RE = re.compile(
    r"(?:http(?:\s+error)?\s*[:=]?\s*(?:404|410)\b|"
    r"\b(?:404|410)\s+(?:not found|gone)\b|"
    r"\berror\s*[:=]?\s*(?:404|410)\b|"
    r"status(?:[_\s:=]+code)?[_\s=:]+(?:404|410)\b|"
    r"(?:c[oó]digo|respuesta|devolvi[oó])\s+(?:http\s+)?(?:404|410)\b|"
    r"[\(\[]\s*404\s*[\)\]]|"
    r"\bcloudflare\b[^.\n]{0,30}\b404\b|"
    r"\b404\b[^.\n]{0,30}\bcloudflare\b)",
    re.IGNORECASE,
)

_DNS_MARKERS = (
    "err_name_not_resolved",
    "err_name_resolution_failed",
    "dns no resuelve",
    "unknown host",
    "temporary failure",
    "gaierror",
    "nodename nor servname",
    "name or service not known",
    "could not resolve host",
    "no address associated with hostname",
    "getaddrinfo failed",
)

_ANTIBOT_MARKERS = (
    "cf-browser-verification",
    "just a moment",
    "_cf_chl_opt",
    "challenge-platform",
    "attention required",
    "verify you are human",
    "access denied",
    "403 forbidden",
    "cloudflare",
    "rate-limit",
    "rate limit",
    "too many requests",
    "get-server bloqueado",
    "anti-bloqueo",
)

_NOT_FOUND_MARKERS = (
    "página no encontrada",
    "pagina no encontrada",
    "page not found",
    "nothing found",
    "el archivo solicitado no existe",
    "enlace expirado o inexistente",
    "no existe o fue eliminado",
    "video not found",
    "file not found",
    "episode not found",
    "content not found",
)

_TIMEOUT_MARKERS = (
    "timed out",
    "timeout",
    "agotó el límite",
    "agoto el limite",
    "err_timed_out",
    "err_connection_timed_out",
    "err_connection_reset",
    "connection reset",
    "descarga incompleta",
)

_NO_PLAYERS_MARKERS = (
    "unsupported url",
    "sin fuentes disponibles",
    "sin streams ni embeds válidos",
    "sin streams ni embeds validos",
    "sin servidores",
    "sin reproductor/episodio",
    "devolvió embed_url válida",
    "devolvio embed_url valida",
    "no se encontró el enlace directo",
    "no se encontro el enlace directo",
    "no se encontró enlace directo",
    "no se encontro enlace directo",
)

_TRANSIENT_OTHER_MARKERS = (
    "sin fuentes válidas",
    "sin fuentes validas",
    "página html en lugar del archivo",
    "pagina html en lugar del archivo",
    "página html",
    "html en lugar del",
    "caducó",
    "caduco",
    "está saturado",
    "esta saturado",
    "demasiadas conexiones simultáneas",
    "demasiadas conexiones simultaneas",
    "no está disponible temporalmente",
    "no esta disponible temporalmente",
)


def classify_download_error(exc_or_msg: BaseException | str | None) -> tuple[ErrorCategory, bool]:
    """Clasifica una excepción o mensaje de error en (categoria, es_pasajero) sin efectos secundarios."""
    if exc_or_msg is None:
        return ("other", False)

    if isinstance(exc_or_msg, socket.gaierror):
        return ("dns", True)
    if isinstance(exc_or_msg, (asyncio.TimeoutError, TimeoutError)):
        return ("timeout", True)

    low = str(exc_or_msg).strip().lower()
    if not low and isinstance(exc_or_msg, BaseException):
        cause = exc_or_msg.__cause__ or exc_or_msg.__context__
        if isinstance(cause, socket.gaierror):
            return ("dns", True)
        if isinstance(cause, (asyncio.TimeoutError, TimeoutError)):
            return ("timeout", True)
        low = str(cause or "").strip().lower()

    if not low:
        return ("other", False)

    if any(marker in low for marker in _DNS_MARKERS):
        return ("dns", True)

    if _NOT_FOUND_STATUS_RE.search(low):
        return ("not_found", False)

    if _ANTIBOT_STATUS_RE.search(low) or any(marker in low for marker in _ANTIBOT_MARKERS):
        return ("antibot", True)

    if any(marker in low for marker in _NOT_FOUND_MARKERS):
        return ("not_found", False)

    if any(marker in low for marker in _TIMEOUT_MARKERS):
        return ("timeout", True)

    if any(marker in low for marker in _NO_PLAYERS_MARKERS):
        return ("no_players", False)

    if any(marker in low for marker in _TRANSIENT_OTHER_MARKERS):
        return ("other", True)

    return ("other", False)
