"""Descarga nativa de enlaces públicos de Mega (archivo y carpeta), sin megatools ni mega.py.

Resumen del protocolo:
  * Archivo : https://mega.nz/file/<ID>#<KEY>   |  https://mega.nz/#!<ID>!<KEY>
  * Carpeta : https://mega.nz/folder/<ID>#<KEY>[/file/<NODO>]  |  https://mega.nz/#F!<ID>!<KEY>
  * KEY de archivo = 32 bytes -> clave AES-128 = k[0:16] XOR k[16:32]; nonce CTR = k[16:24].
  * KEY de carpeta = 16 bytes (clave maestra; descifra con AES-ECB la clave de cada nodo).
  * El CDN entrega el contenido cifrado con AES-128-CTR; aquí se descifra en streaming y se
    puede reanudar desde cualquier offset alineado a 16 bytes.

La capa HTTP está aislada en ``MegaHttp`` para poder simularla en tests.
La verificación MAC de Mega no se implementa: se valida el tamaño final del archivo.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import itertools
import json
import logging
import random
import re
import struct
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import aiohttp

from core import net_guard
from core.error_classify import HostLinkError
from core.ffmpeg_engine import JobCancelledError

logger = logging.getLogger("hydrocompress.mega")

MEGA_API_URL = "https://g.api.mega.co.nz/cs"
_CHUNK = 256 * 1024  # múltiplo de 16 (tamaño de bloque AES)
_MAX_API_TRIES = 5
_MAX_DL_TRIES = 6
_MAX_TREE_DEPTH = 64
_MEGA_HOSTS = frozenset({"mega.nz", "mega.co.nz", "mega.io"})

ProgressCb = Callable[[int, int, float], Awaitable[None]]


def _collect_net_errors() -> tuple[type[BaseException], ...]:
    errs: list[type[BaseException]] = [asyncio.TimeoutError, TimeoutError, ConnectionError, OSError]
    client_err = getattr(aiohttp, "ClientError", None)
    if isinstance(client_err, type):
        errs.append(client_err)
    return tuple(errs)


_NET_ERRORS = _collect_net_errors()


# --------------------------------------------------------------------------- errores


class MegaError(HostLinkError):
    """Error controlado de Mega con mensaje listo para mostrar al usuario."""


class MegaQuotaError(MegaError):
    """Cuota de transferencia anónima agotada (HTTP 509 / error -17)."""


class MegaCryptoMissingError(MegaError):
    """No hay ninguna librería AES disponible (pycryptodomex o cryptography)."""


_API_ERRORS: dict[int, str] = {
    -1: "error interno de Mega",
    -2: "petición inválida a Mega",
    -3: "Mega está saturado, reintenta en unos minutos",
    -4: "límite de peticiones de Mega alcanzado, reintenta en unos minutos",
    -5: "Mega no pudo completar la operación",
    -6: "demasiadas conexiones simultáneas a Mega",
    -7: "rango solicitado fuera de límites",
    -8: "enlace expirado o inexistente en Mega",
    -9: "enlace expirado o inexistente en Mega (el archivo fue eliminado o la clave no coincide)",
    -11: "acceso denegado por Mega (enlace privado o clave incorrecta)",
    -14: "clave de descifrado inválida",
    -16: "Mega bloqueó este contenido (retirado por infracción de términos)",
    -17: "cuota de transferencia de Mega agotada para esta IP",
    -18: "Mega no está disponible temporalmente",
    -19: "demasiadas conexiones simultáneas a Mega",
}
_RETRYABLE_API_CODES = frozenset({-3, -4, -18, -19})


def _api_error_text(code: int) -> str:
    return _API_ERRORS.get(code, f"error {code} de la API de Mega")


# --------------------------------------------------------------------------- cifrado


class _Backend:
    """Contrato mínimo de AES que necesita Mega."""

    name = ""

    def ecb_decrypt(self, key: bytes, data: bytes) -> bytes:
        raise NotImplementedError

    def cbc_decrypt(self, key: bytes, data: bytes) -> bytes:
        raise NotImplementedError

    def ctr(self, key: bytes, iv16: bytes) -> Callable[[bytes], bytes]:
        raise NotImplementedError


class _PyCryptoBackend(_Backend):
    def __init__(self, pkg: str) -> None:
        self.name = pkg
        self._aes = importlib.import_module(f"{pkg}.Cipher.AES")
        self._counter = importlib.import_module(f"{pkg}.Util.Counter")

    def ecb_decrypt(self, key: bytes, data: bytes) -> bytes:
        return self._aes.new(key, self._aes.MODE_ECB).decrypt(data)

    def cbc_decrypt(self, key: bytes, data: bytes) -> bytes:
        return self._aes.new(key, self._aes.MODE_CBC, iv=b"\0" * 16).decrypt(data)

    def ctr(self, key: bytes, iv16: bytes) -> Callable[[bytes], bytes]:
        ctr = self._counter.new(128, initial_value=int.from_bytes(iv16, "big"))
        return self._aes.new(key, self._aes.MODE_CTR, counter=ctr).decrypt


class _CryptographyBackend(_Backend):
    name = "cryptography"

    def __init__(self) -> None:
        mod = importlib.import_module("cryptography.hazmat.primitives.ciphers")
        self._cipher = mod.Cipher
        self._algorithms = mod.algorithms
        self._modes = mod.modes

    def _run(self, key: bytes, mode: Any, data: bytes) -> bytes:
        dec = self._cipher(self._algorithms.AES(key), mode).decryptor()
        return dec.update(data) + dec.finalize()

    def ecb_decrypt(self, key: bytes, data: bytes) -> bytes:
        return self._run(key, self._modes.ECB(), data)

    def cbc_decrypt(self, key: bytes, data: bytes) -> bytes:
        return self._run(key, self._modes.CBC(b"\0" * 16), data)

    def ctr(self, key: bytes, iv16: bytes) -> Callable[[bytes], bytes]:
        return self._cipher(self._algorithms.AES(key), self._modes.CTR(iv16)).decryptor().update


_backend: _Backend | None = None


def _load_backend() -> _Backend:
    """Devuelve el primer backend AES disponible (pycryptodomex > pycryptodome > cryptography)."""
    global _backend
    if _backend is not None:
        return _backend
    for pkg in ("Cryptodome", "Crypto"):
        try:
            _backend = _PyCryptoBackend(pkg)
            return _backend
        except Exception:  # noqa: BLE001 - paquete ausente o incompatible
            continue
    try:
        _backend = _CryptographyBackend()
        return _backend
    except Exception:  # noqa: BLE001
        pass
    raise MegaCryptoMissingError(
        "Falta una librería AES para descifrar Mega. Instala `pycryptodomex` "
        "(pip install pycryptodomex) o permite instalaciones pip en la red del servidor."
    )


def reset_backend_cache() -> None:
    global _backend
    _backend = None


# --------------------------------------------------------------------------- utilidades de claves


def _b64d(data: str) -> bytes:
    clean = unquote(data or "").strip().replace(",", "")
    clean += "=" * (-len(clean) % 4)
    try:
        return base64.urlsafe_b64decode(clean.encode("ascii"))
    except Exception as exc:  # noqa: BLE001
        raise MegaError("Clave de Mega con formato inválido.") from exc


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def fold_file_key(raw: bytes) -> tuple[bytes, bytes]:
    """Devuelve (clave AES-128, nonce de 8 bytes) a partir de la clave de archivo de 32 bytes."""
    if len(raw) == 32:
        key = bytes(a ^ b for a, b in zip(raw[:16], raw[16:32]))
        return key, raw[16:24]
    raise MegaError("Clave de archivo de Mega con longitud inválida (el enlace parece incompleto).")


def decrypt_attrs(backend: _Backend, key16: bytes, at_b64: str) -> dict[str, Any]:
    data = _b64d(at_b64)
    data = data[: len(data) - (len(data) % 16)]
    if not data:
        raise MegaError("Atributos de Mega vacíos.")
    plain = backend.cbc_decrypt(key16, data).rstrip(b"\0")
    if not plain.startswith(b"MEGA"):
        raise MegaError("No se pudieron descifrar los atributos de Mega (clave incorrecta).")
    try:
        parsed = json.loads(plain[4:].decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise MegaError("Atributos de Mega corruptos.") from exc
    return parsed if isinstance(parsed, dict) else {}


def _safe_name(name: str, fallback: str = "mega_file") -> str:
    clean = re.sub(r'[\\/\x00-\x1f<>:"|?*]', "_", name or "").strip(" .")
    return clean[:180] or fallback


# --------------------------------------------------------------------------- enlaces


@dataclass(frozen=True, slots=True)
class MegaLink:
    kind: str  # "file" | "folder"
    root_id: str
    key: str
    sub_kind: str = ""  # "file" | "folder" | "" (nodo concreto dentro de una carpeta)
    sub_id: str = ""


_ID = r"[A-Za-z0-9_-]{8}"
_KEY = r"[A-Za-z0-9_\-]+"


def is_mega_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host in _MEGA_HOSTS or any(host.endswith(f".{h}") for h in _MEGA_HOSTS)


def parse_mega_url(url: str) -> MegaLink:
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if not is_mega_url(raw):
        raise MegaError("No es un enlace de Mega.")
    path = parsed.path.rstrip("/")
    frag = unquote(parsed.fragment or "")

    link: MegaLink | None = None
    m_new = re.fullmatch(rf"/(file|folder|embed)/({_ID})", path)
    if m_new:
        kind = "folder" if m_new.group(1) == "folder" else "file"
        key_part, _, rest = frag.partition("/")
        key = re.match(_KEY, key_part)
        sub_kind = sub_id = ""
        if kind == "folder" and rest:
            m_sub = re.fullmatch(rf"(file|folder)/({_ID})/?", rest)
            if m_sub:
                sub_kind, sub_id = m_sub.group(1), m_sub.group(2)
        link = MegaLink(kind, m_new.group(2), key.group(0) if key else "", sub_kind, sub_id)
    else:
        m_old = re.fullmatch(rf"(F?)!({_ID})!({_KEY})(?:[!?]({_ID}))?", frag)
        if m_old:
            is_folder = bool(m_old.group(1))
            link = MegaLink(
                "folder" if is_folder else "file",
                m_old.group(2),
                m_old.group(3),
                "file" if (is_folder and m_old.group(4)) else "",
                m_old.group(4) or "",
            )
    if link is None:
        raise MegaError("Enlace de Mega no reconocido (se esperaba mega.nz/file/… o mega.nz/folder/…).")

    expected_len = 32 if link.kind == "file" else 16
    if not link.key or len(_b64d(link.key)) != expected_len:
        raise MegaError(
            "El enlace de Mega no incluye la clave completa. Copia el enlace entero, "
            "incluida la parte que sigue a «#»."
        )
    return link


# --------------------------------------------------------------------------- modelos


@dataclass(slots=True)
class MegaNode:
    handle: str
    name: str
    size: int
    key: bytes
    nonce: bytes
    folder_id: str = ""
    folder_key: str = ""
    rel_dir: str = ""
    url: str = ""

    @property
    def rel_path(self) -> str:
        return f"{self.rel_dir}/{self.name}" if self.rel_dir else self.name


@dataclass(slots=True)
class MegaListing:
    kind: str  # "file" | "folder"
    name: str
    nodes: list[MegaNode] = field(default_factory=list)
    skipped: int = 0

    @property
    def total_size(self) -> int:
        return sum(n.size for n in self.nodes)


# --------------------------------------------------------------------------- transporte HTTP


@dataclass(slots=True)
class MegaResponse:
    status: int
    headers: dict[str, str]
    chunks: Callable[[], AsyncIterator[bytes]]


def _aiohttp_proxy(url: str) -> str | None:
    proxy = net_guard.get_active_proxy(url)
    if proxy and urlparse(proxy).scheme.lower() in {"http", "https"}:
        return proxy
    return None


class MegaHttp:
    """Transporte HTTP mínimo sobre aiohttp (aislado para poder sustituirlo en tests)."""

    def __init__(self) -> None:
        self._session: Any = None

    async def __aenter__(self) -> "MegaHttp":
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=90)
        self._session = aiohttp.ClientSession(
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"},
        )
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def post_json(self, params: dict[str, str], body: str) -> Any:
        kw: dict[str, Any] = {
            "params": params,
            "data": body,
            "headers": {"Content-Type": "application/json"},
            "timeout": aiohttp.ClientTimeout(total=40),
        }
        proxy = _aiohttp_proxy(MEGA_API_URL)
        if proxy:
            kw["proxy"] = proxy
        async with self._session.post(MEGA_API_URL, **kw) as resp:
            if resp.status >= 500:
                raise ConnectionError(f"HTTP {resp.status} desde la API de Mega")
            return await resp.json(content_type=None)

    @asynccontextmanager
    async def stream(self, url: str, headers: dict[str, str] | None = None) -> AsyncIterator[MegaResponse]:
        kw: dict[str, Any] = {"headers": headers or {}, "allow_redirects": False}
        proxy = _aiohttp_proxy(url)
        if proxy:
            kw["proxy"] = proxy
        async with self._session.get(url, **kw) as resp:

            async def _iter() -> AsyncIterator[bytes]:
                async for chunk in resp.content.iter_chunked(_CHUNK):
                    yield chunk

            yield MegaResponse(resp.status, {k.lower(): v for k, v in resp.headers.items()}, _iter)


def _validate_cdn_url(url: str) -> str:
    from core.web_sniffer import _validate_external_url  # import diferido: evita ciclos

    return _validate_external_url(url)


# --------------------------------------------------------------------------- cliente


class MegaClient:
    def __init__(self, http: MegaHttp | None = None, bin_dir: Path | None = None) -> None:
        self.http = http or MegaHttp()
        self.bin_dir = bin_dir
        self._seq = itertools.count(random.randint(0, 0xFFFFFF))

    async def __aenter__(self) -> "MegaClient":
        await self.http.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.http.__aexit__(*exc)

    async def _backend(self) -> _Backend:
        try:
            return _load_backend()
        except MegaCryptoMissingError:
            from core.ffmpeg_bootstrap import ensure_mega_crypto

            if await asyncio.to_thread(ensure_mega_crypto, self.bin_dir):
                reset_backend_cache()
                return _load_backend()
            raise

    async def _api(self, cmd: dict[str, Any], folder_id: str = "") -> dict[str, Any]:
        params = {"id": str(next(self._seq))}
        if folder_id:
            params["n"] = folder_id
        body = json.dumps([cmd])
        last_text = ""
        for attempt in range(_MAX_API_TRIES):
            try:
                data = await self.http.post_json(params, body)
            except _NET_ERRORS as exc:
                last_text = str(exc) or type(exc).__name__
                if attempt == _MAX_API_TRIES - 1:
                    raise MegaError(f"No se pudo contactar con Mega: {last_text}") from exc
                await asyncio.sleep(min(20.0, 1.5 * 2**attempt))
                continue

            code: int | None = None
            if isinstance(data, int):
                code = data
            elif isinstance(data, list) and data:
                first = data[0]
                if isinstance(first, int):
                    code = first
                elif isinstance(first, dict):
                    if isinstance(first.get("e"), int) and first["e"] < 0:
                        code = first["e"]
                    else:
                        return first
            if code is None:
                raise MegaError("Respuesta inesperada de la API de Mega.")
            if code == -17:
                raise MegaQuotaError(_api_error_text(code) + ". Reintenta más tarde o usa un proxy (/proxy).")
            if code in _RETRYABLE_API_CODES and attempt < _MAX_API_TRIES - 1:
                await asyncio.sleep(min(30.0, (3.0 if code == -4 else 1.0) * 2**attempt))
                continue
            raise MegaError(f"Mega: {_api_error_text(code)} ({code}).")
        raise MegaError(f"Mega no respondió correctamente ({last_text or 'reintentos agotados'}).")

    # ---- resolución de enlaces -------------------------------------------------

    async def resolve(self, url: str) -> MegaListing:
        link = parse_mega_url(url)
        backend = await self._backend()
        if link.kind == "file":
            return await self._resolve_file(link, backend)
        return await self._resolve_folder(link, backend)

    async def _resolve_file(self, link: MegaLink, backend: _Backend) -> MegaListing:
        key16, nonce = fold_file_key(_b64d(link.key))
        info = await self._api({"a": "g", "g": 1, "p": link.root_id})
        at = info.get("at")
        if not isinstance(at, str):
            raise MegaError("Mega no devolvió los atributos del archivo.")
        attrs = decrypt_attrs(backend, key16, at)
        name = _safe_name(str(attrs.get("n") or ""), f"mega_{link.root_id}")
        node = MegaNode(
            handle=link.root_id,
            name=name,
            size=int(info.get("s") or 0),
            key=key16,
            nonce=nonce,
            url=f"https://mega.nz/file/{link.root_id}#{link.key}",
        )
        return MegaListing(kind="file", name=name, nodes=[node])

    async def _resolve_folder(self, link: MegaLink, backend: _Backend) -> MegaListing:
        master = _b64d(link.key)
        res = await self._api({"a": "f", "c": 1, "r": 1}, folder_id=link.root_id)
        raw_nodes = res.get("f")
        if not isinstance(raw_nodes, list) or not raw_nodes:
            raise MegaError("La carpeta de Mega está vacía o no es accesible.")

        info: dict[str, dict[str, Any]] = {}
        skipped = 0
        for n in raw_nodes:
            if not isinstance(n, dict) or n.get("t") not in (0, 1):
                continue
            handle = str(n.get("h") or "")
            try:
                enc_key = _pick_node_key(str(n.get("k") or ""), link.root_id)
                raw_key = backend.ecb_decrypt(master, enc_key)
                if n["t"] == 0:
                    key16, nonce = fold_file_key(raw_key)
                else:
                    key16, nonce = raw_key[:16], b""
                attrs = decrypt_attrs(backend, key16, str(n.get("a") or ""))
            except (MegaError, ValueError, KeyError):
                skipped += 1
                continue
            info[handle] = {
                "t": n["t"],
                "p": str(n.get("p") or ""),
                "name": _safe_name(str(attrs.get("n") or ""), handle),
                "size": int(n.get("s") or 0),
                "key": key16,
                "nonce": nonce,
            }

        root = info.get(link.root_id)
        if root is None:
            raise MegaError("Clave de carpeta de Mega incorrecta o enlace incompleto.")

        def _chain(handle: str) -> list[str]:
            """Handles desde el nodo hasta (sin incluir) la raíz de la carpeta."""
            out: list[str] = []
            cur = handle
            for _ in range(_MAX_TREE_DEPTH):
                if cur == link.root_id or cur not in info:
                    break
                out.append(cur)
                cur = info[cur]["p"]
            return out

        nodes: list[MegaNode] = []
        for handle, meta in info.items():
            if meta["t"] != 0:
                continue
            chain = _chain(handle)  # [archivo, padre, abuelo, ...]
            if link.sub_kind == "file" and handle != link.sub_id:
                continue
            if link.sub_kind == "folder" and link.sub_id not in chain[1:]:
                continue
            dirs = [info[h]["name"] for h in reversed(chain[1:])]
            nodes.append(
                MegaNode(
                    handle=handle,
                    name=meta["name"],
                    size=meta["size"],
                    key=meta["key"],
                    nonce=meta["nonce"],
                    folder_id=link.root_id,
                    folder_key=link.key,
                    rel_dir="/".join(dirs),
                    url=f"https://mega.nz/folder/{link.root_id}#{link.key}/file/{handle}",
                )
            )
        if link.sub_kind == "file" and not nodes:
            raise MegaError("El archivo indicado no se encuentra dentro de la carpeta de Mega.")
        nodes.sort(key=lambda x: x.rel_path.lower())
        return MegaListing(kind="folder", name=root["name"], nodes=nodes, skipped=skipped)

    # ---- descarga -------------------------------------------------------------

    async def _download_url(self, node: MegaNode) -> tuple[str, int]:
        cmd: dict[str, Any] = {"a": "g", "g": 1}
        cmd["n" if node.folder_id else "p"] = node.handle
        res = await self._api(cmd, folder_id=node.folder_id)
        url = res.get("g")
        if not isinstance(url, str) or not url.startswith("http"):
            raise MegaError("Mega no devolvió enlace de descarga (cuota agotada o archivo bloqueado).")
        return url, int(res.get("s") or node.size)

    async def download_node(
        self,
        node: MegaNode,
        out_path: Path,
        cancel_event: asyncio.Event,
        on_progress: ProgressCb | None = None,
    ) -> Path:
        backend = await self._backend()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        total = int(node.size)
        existing = out_path.stat().st_size if out_path.is_file() else 0
        if total and existing == total:
            return out_path
        done = existing - (existing % 16) if 0 < existing < total else 0

        state = _Progress(on_progress, done)
        last_err = ""
        for attempt in range(_MAX_DL_TRIES):
            if cancel_event.is_set():
                raise JobCancelledError("Descarga cancelada por el usuario.")
            dl_url, size = await self._download_url(node)
            total = total or size
            try:
                done = await self._pump(_validate_cdn_url(dl_url), out_path, node, done, total, backend, cancel_event, state)
            except _NET_ERRORS as exc:
                last_err = str(exc) or type(exc).__name__
                on_disk = out_path.stat().st_size if out_path.is_file() else 0
                done = on_disk - (on_disk % 16)
                logger.warning("Mega: corte de red (%s); reanudando en %d/%d (intento %d).", last_err, done, total, attempt + 1)
                await asyncio.sleep(min(30.0, 2.0**attempt))
                continue
            if total <= 0 or done >= total:
                break
            logger.warning("Mega: flujo terminó antes de tiempo (%d/%d); reanudando.", done, total)
            await asyncio.sleep(1.0)
        else:
            raise MegaError(f"Descarga de Mega incompleta ({last_err or 'conexión cortada'}).")

        final = out_path.stat().st_size if out_path.is_file() else 0
        if total and final != total:
            raise MegaError(f"Descarga de Mega incompleta: {final} de {total} bytes.")
        await state.flush(final, total)
        return out_path

    async def _pump(
        self,
        dl_url: str,
        out_path: Path,
        node: MegaNode,
        start: int,
        total: int,
        backend: _Backend,
        cancel_event: asyncio.Event,
        state: "_Progress",
    ) -> int:
        """Una conexión al CDN: descifra y escribe desde `start`. Devuelve el offset alcanzado."""
        if start == 0:
            attempts: list[tuple[str, dict[str, str], str]] = [(dl_url, {}, "plain")]
        else:
            attempts = [
                (f"{dl_url}/{start}-{total - 1}", {}, "path"),
                (dl_url, {"Range": f"bytes={start}-"}, "header"),
            ]
        for idx, (u, hdrs, mode) in enumerate(attempts):
            async with self.http.stream(u, hdrs) as resp:
                if resp.status == 509:
                    left = resp.headers.get("x-mega-time-left", "")
                    extra = f" (liberan en ~{int(left) // 60 + 1} min)" if left.isdigit() else ""
                    raise MegaQuotaError(
                        f"Cuota de transferencia de Mega agotada para esta IP{extra}. Reintenta más tarde o usa un proxy (/proxy)."
                    )
                if resp.status not in (200, 206):
                    if idx < len(attempts) - 1:
                        continue
                    raise MegaError(f"El CDN de Mega respondió HTTP {resp.status}.")

                clen = resp.headers.get("content-length", "")
                clen_i = int(clen) if clen.isdigit() else 0
                if mode == "path":
                    partial = not (start > 0 and total > 0 and clen_i == total)
                elif mode == "header":
                    partial = resp.status == 206
                else:
                    partial = True
                eff_start = start if partial else 0
                if not partial:
                    state.reset(0)

                dec = backend.ctr(node.key, node.nonce + struct.pack(">Q", eff_start // 16))
                pos = eff_start
                mode_open = "r+b" if out_path.is_file() else "wb"
                with out_path.open(mode_open) as fp:
                    fp.seek(eff_start)
                    fp.truncate()
                    async for chunk in resp.chunks():
                        if cancel_event.is_set():
                            raise JobCancelledError("Descarga cancelada por el usuario.")
                        if not chunk:
                            continue
                        if total > 0 and pos + len(chunk) > total:
                            chunk = chunk[: total - pos]
                        fp.write(dec(chunk))
                        pos += len(chunk)
                        await state.tick(pos, total)
                        if total > 0 and pos >= total:
                            break
                return pos
        raise MegaError("No se pudo abrir la descarga de Mega.")


class _Progress:
    """Calcula velocidad de la sesión actual y limita el ritmo de callbacks."""

    def __init__(self, cb: ProgressCb | None, base: int) -> None:
        self.cb = cb
        self.t0 = time.monotonic()
        self.base = base
        self.last = 0.0

    def reset(self, base: int) -> None:
        self.base = base
        self.t0 = time.monotonic()

    async def tick(self, pos: int, total: int) -> None:
        now = time.monotonic()
        if self.cb and (now - self.last >= 1.5 or (total > 0 and pos >= total)):
            self.last = now
            await self.cb(pos, total, max(0, pos - self.base) / max(0.2, now - self.t0))

    async def flush(self, pos: int, total: int) -> None:
        if self.cb:
            await self.cb(pos, total, max(0, pos - self.base) / max(0.2, time.monotonic() - self.t0))


def _pick_node_key(k_field: str, root_id: str) -> bytes:
    """Extrae la clave cifrada del campo `k` ("owner:clave[/owner:clave]")."""
    candidates: list[tuple[str, str]] = []
    for part in k_field.split("/"):
        owner, sep, val = part.partition(":")
        if sep and val:
            candidates.append((owner, val))
    if not candidates:
        raise MegaError("Nodo de Mega sin clave.")
    for owner, val in candidates:
        if owner == root_id:
            return _b64d(val)
    return _b64d(candidates[0][1])


# --------------------------------------------------------------------------- API de alto nivel


async def probe_mega(url: str, bin_dir: Path | None = None) -> MegaListing:
    """Resuelve un enlace de Mega (archivo o carpeta) sin descargar contenido."""
    async with MegaClient(bin_dir=bin_dir) as cli:
        return await cli.resolve(url)


async def download_mega_url(
    url: str,
    dest_dir: Path,
    cancel_event: asyncio.Event,
    on_progress: ProgressCb | None = None,
    bin_dir: Path | None = None,
) -> Path:
    """Descarga un único archivo de Mega (enlace de archivo o nodo concreto de una carpeta)."""
    async with MegaClient(bin_dir=bin_dir) as cli:
        listing = await cli.resolve(url)
        if not listing.nodes:
            raise MegaError("La carpeta de Mega no contiene archivos.")
        if len(listing.nodes) > 1:
            raise MegaError(
                f"La carpeta de Mega contiene {len(listing.nodes)} archivos; "
                "envía el enlace para elegir y encolarlos individualmente."
            )
        node = listing.nodes[0]
        return await cli.download_node(node, dest_dir / _safe_name(node.name), cancel_event, on_progress)
