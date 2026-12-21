"""Traducción de rutas entre Windows y WSL para la autoingesta.

Claude Code para Windows nativo ejecuta el núcleo dentro de Ubuntu (WSL) a
través del intermediario ``python3.exe``. Los argumentos con forma de ruta los
traduce el intermediario, pero el JSON que llega por stdin (``transcript_path``
y ``cwd`` de los hooks) y el contenido de los paquetes (``content_file``) llegan
con rutas de Windows. Este módulo las traduce en los dos sentidos.

Forma parte de la ruta del hook: debe funcionar en Python 3.9 y solo usa la
biblioteca estándar. Todas las funciones aceptan por parámetro la plataforma y
la carpeta de montaje (``/mnt``) para poder probarse en macOS.
"""

from __future__ import annotations

import os
import re
import sys
from typing import Callable, Mapping, Optional

MONTAJE = "/mnt"
# Solo para pruebas: sustituyen a sys.platform y a /mnt en las llamadas que no
# reciben esos valores por parámetro.
PLATAFORMA: Optional[str] = None

_UNIDAD = re.compile(r"^([A-Za-z]):[\\/](.*)$", re.S)
_UNIDAD_SOLA = re.compile(r"^([A-Za-z]):[\\/]?$")
_UNC_WSL = re.compile(r"^[\\/]{2}(?:wsl\.localhost|wsl\$)[\\/]([^\\/]+)(?:[\\/](.*))?$", re.S | re.I)
_UNC = re.compile(r"^\\\\[^\\/]")


def _es_linux(plataforma: Optional[str]) -> bool:
    if plataforma is None:
        plataforma = sys.platform if PLATAFORMA is None else PLATAFORMA
    return plataforma.startswith("linux")


def montaje_actual(montaje: Optional[str] = None) -> str:
    """Carpeta de montaje de las unidades de Windows (``/mnt`` salvo en pruebas)."""

    return MONTAJE if montaje is None else montaje


def es_wsl(
    environ: Optional[Mapping[str, str]] = None,
    *,
    plataforma: Optional[str] = None,
    leer: Optional[Callable[[str], str]] = None,
    existe: Optional[Callable[[str], bool]] = None,
) -> bool:
    """True si el proceso corre dentro de WSL.

    Se detecta con ``WSL_DISTRO_NAME``, con el registro de interoperabilidad
    ``/proc/sys/fs/binfmt_misc/WSLInterop`` o con "microsoft" en ``/proc/version``.
    """

    if not _es_linux(plataforma):
        return False
    env = os.environ if environ is None else environ
    if env.get("WSL_DISTRO_NAME"):
        return True
    comprobar = os.path.exists if existe is None else existe
    try:
        if comprobar("/proc/sys/fs/binfmt_misc/WSLInterop"):
            return True
    except OSError:
        pass
    if leer is None:

        def leer(ruta: str) -> str:
            with open(ruta, "r", encoding="utf-8", errors="replace") as archivo:
                return archivo.read(4096)

    try:
        return "microsoft" in leer("/proc/version").lower()
    except OSError:
        return False


def es_ruta_windows(texto: object) -> bool:
    """True si ``texto`` tiene forma de ruta de Windows.

    Cuenta ``C:\\...``, ``C:/...``, ``C:`` y las rutas UNC (``\\\\servidor\\...``,
    ``\\\\wsl.localhost\\<distro>\\...``). No mira la plataforma ni el disco: sirve
    para saber si una ruta vino de Claude Code para Windows y si, después de
    ``ruta_desde_windows``, quedó sin equivalente en WSL.
    """

    if not isinstance(texto, str) or not texto:
        return False
    return bool(_UNIDAD.match(texto) or _UNIDAD_SOLA.match(texto) or _UNC_WSL.match(texto) or _UNC.match(texto))


def ruta_desde_windows(
    texto: str,
    *,
    environ: Optional[Mapping[str, str]] = None,
    plataforma: Optional[str] = None,
    montaje: Optional[str] = None,
) -> str:
    """Convierte una ruta de Windows a la ruta equivalente de Linux (WSL).

    - ``C:\\x\\y`` o ``C:/x/y`` → ``/mnt/c/x/y`` si existe ``/mnt/c``.
    - ``\\\\wsl$\\<distro>\\x`` o ``\\\\wsl.localhost\\<distro>\\x`` → ``/x`` si
      ``<distro>`` coincide con ``WSL_DISTRO_NAME``.

    En cualquier otro caso (otra plataforma, otra ruta, sin ``/mnt/<letra>``)
    devuelve el texto sin cambios.
    """

    if not isinstance(texto, str) or not texto or not _es_linux(plataforma):
        return texto
    coincidencia = _UNIDAD.match(texto) or _UNIDAD_SOLA.match(texto)
    if coincidencia is not None:
        letra = coincidencia.group(1).lower()
        base = montaje_actual(montaje).rstrip("/") + "/" + letra
        if not os.path.isdir(base):
            return texto
        resto = coincidencia.group(2) if coincidencia.re is _UNIDAD else ""
        resto = (resto or "").replace("\\", "/").strip("/")
        return base + ("/" + resto if resto else "")
    coincidencia = _UNC_WSL.match(texto)
    if coincidencia is not None:
        env = os.environ if environ is None else environ
        distro = env.get("WSL_DISTRO_NAME") or ""
        if distro and coincidencia.group(1).lower() == distro.lower():
            resto = (coincidencia.group(2) or "").replace("\\", "/").strip("/")
            return "/" + resto
    return texto


def ruta_a_windows(
    ruta: "str | os.PathLike[str]",
    *,
    montaje: Optional[str] = None,
    distro: Optional[str] = None,
    separador: str = "\\",
) -> Optional[str]:
    """Convierte una ruta de Linux (WSL) a su forma de Windows.

    ``/mnt/c/x/y`` → ``C:\\x\\y`` (o ``C:/x/y`` con ``separador="/"``). Las
    demás rutas absolutas se convierten a ``\\\\wsl.localhost\\<distro>\\...`` si
    se conoce la distribución. Devuelve None si no hay forma de Windows.
    """

    texto = os.fspath(ruta).replace("\\", "/")
    if not texto.startswith("/"):
        return None
    prefijo = montaje_actual(montaje).rstrip("/") + "/"
    if texto.startswith(prefijo):
        resto = texto[len(prefijo):]
        letra, _, cola = resto.partition("/")
        if len(letra) == 1 and letra.isalpha():
            cola = cola.strip("/")
            unidad = letra.upper() + ":"
            return unidad + separador + cola.replace("/", separador) if cola else unidad + separador
    if distro:
        cola = texto.strip("/")
        base = separador * 2 + "wsl.localhost" + separador + distro
        return base + (separador + cola.replace("/", separador) if cola else "")
    return None


def unidad_de_ruta(ruta: "str | os.PathLike[str]", *, montaje: Optional[str] = None) -> Optional[str]:
    """Carpeta de la unidad de Windows (``<montaje>/<letra>``) que contiene ``ruta``, o None.

    Solo mira el texto: la unidad puede no estar montada (el intermediario
    traduce ``E:\\x`` a ``/mnt/e/x`` igual que ``wslpath``).
    """

    prefijo = montaje_actual(montaje).rstrip("/") + "/"
    texto = os.fspath(ruta).replace("\\", "/")
    if not texto.startswith(prefijo):
        return None
    letra = texto[len(prefijo):].split("/", 1)[0]
    if len(letra) != 1 or not letra.isalpha():
        return None
    return prefijo + letra


def perfil_de_ruta(ruta: str, *, montaje: Optional[str] = None) -> Optional[str]:
    """Perfil de Windows (``<montaje>/<unidad>/Users/<usuario>``) que contiene ``ruta``, o None.

    Sirve para interpretar ``~`` en las sesiones de Claude Code para Windows sin
    preguntar a Windows (la ruta del hook no puede esperar a ``cmd.exe``).
    """

    prefijo = montaje_actual(montaje).rstrip("/") + "/"
    texto = ruta.replace("\\", "/")
    if not texto.startswith(prefijo):
        return None
    partes = texto[len(prefijo):].split("/")
    if len(partes) < 3 or len(partes[0]) != 1 or not partes[0].isalpha():
        return None
    if partes[1].lower() != "users" or not partes[2] or partes[2].lower() in ("public", "default", "all users"):
        return None
    return prefijo + "/".join(partes[:3])


def regla_desde_windows(ruta_windows: str) -> str:
    """Ruta de Windows en la sintaxis de reglas de permisos de Claude Code.

    Claude Code para Windows normaliza las rutas a forma POSIX antes de comparar
    (``C:\\Users\\x`` → ``/c/Users/x``) y una ruta absoluta en una regla empieza
    por ``//``: ``Edit(//c/Users/x/**)``. Las rutas UNC quedan como
    ``//wsl.localhost/<distro>/...``.
    """

    texto = ruta_windows.replace("\\", "/")
    coincidencia = re.match(r"^([A-Za-z]):(?:/(.*))?$", texto, re.S)
    if coincidencia is not None:
        cola = (coincidencia.group(2) or "").strip("/")
        return "//" + coincidencia.group(1).lower() + ("/" + cola if cola else "")
    return "//" + texto.lstrip("/")
