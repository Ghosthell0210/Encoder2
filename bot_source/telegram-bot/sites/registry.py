"""Registro central de SiteHandler por dominio (por ahora vacío para mantener el flujo actual)."""

from __future__ import annotations

from sites.base import SiteHandler

_HANDLERS: list[SiteHandler] = []


def register_site_handler(handler: SiteHandler) -> None:
    """Registra un SiteHandler si no estaba ya presente."""
    if handler not in _HANDLERS:
        _HANDLERS.append(handler)


def unregister_site_handler(handler: SiteHandler) -> None:
    """Elimina un SiteHandler del registro."""
    if handler in _HANDLERS:
        _HANDLERS.remove(handler)


def clear_site_handlers() -> None:
    """Vacía la lista de handlers registrados."""
    _HANDLERS.clear()


def list_site_handlers() -> tuple[SiteHandler, ...]:
    """Devuelve los handlers registrados actualmente."""
    return tuple(_HANDLERS)


def get_site_handler(url: str) -> SiteHandler | None:
    """Devuelve el SiteHandler correspondiente a la URL por dominio, o None si ninguno aplica."""
    clean_url = (url or "").strip()
    if not clean_url:
        return None
    for handler in _HANDLERS:
        if handler.matches(clean_url):
            return handler
    return None
