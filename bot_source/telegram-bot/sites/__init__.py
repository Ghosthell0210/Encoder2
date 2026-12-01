"""Paquete para handlers desacoplados por sitio de streaming (sites/<sitio>/)."""

from sites.base import SiteHandler, SiteOption
from sites.registry import (
    clear_site_handlers,
    get_site_handler,
    list_site_handlers,
    register_site_handler,
    unregister_site_handler,
)

__all__ = [
    "SiteHandler",
    "SiteOption",
    "clear_site_handlers",
    "get_site_handler",
    "list_site_handlers",
    "register_site_handler",
    "unregister_site_handler",
]
