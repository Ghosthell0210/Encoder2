"""Interfaz común y tipos de datos para handlers por sitio en sites/<sitio>/."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class SiteOption:
    """Opción de stream o descarga devuelta por un SiteHandler."""

    url: str
    height: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    estimated_bytes: int = 0
    label: str = ""
    format_id: str = ""
    is_direct_file: bool = False
    title: str = ""
    duration: float = 0.0
    filename: str = ""


class SiteHandler(ABC):
    """Contrato común que cada sitio implementa en sites/<sitio>/."""

    name: str = ""
    supports_search: bool = False
    handles_download: bool = True

    @abstractmethod
    def matches(self, url: str) -> bool:
        """Devuelve True si este handler corresponde al dominio/URL recibido."""

    @abstractmethod
    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        """Obtiene las opciones disponibles (resolución, URL, cabeceras, tamaño estimado)."""

