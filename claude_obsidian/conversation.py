"""Normalización determinista de transcripciones de conversaciones.

Este módulo forma parte de la ruta del hook de autoingesta: debe funcionar en
Python 3.9 y no puede importar ``transaction`` ni ``cli``. Solo depende de la
biblioteca estándar y de ``paths``.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from .paths import canonical, is_relative_to, read_open_flags

NORMALIZADOR = "claude-obsidian.conversation.v1"
LIMITE_TURNO_RECORTADO = 2000
MARCA_RECORTE = "… [recortado]"
ARCHIVO_IGNORAR = ".segundo-cerebro-ignorar"
FRASES_EXCLUSION = (
    "no guardes esta conversacion",
    "no guardes esta sesion",
    "no ingieras esta conversacion",
)


class AutoingestaError(RuntimeError):
    """Error con código estable (MAYÚSCULAS_INGLÉS) de la autoingesta."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Turno(NamedTuple):
    rol: str  # "usuario" o "asistente"
    texto: str
    marca: Optional[str]  # marca de tiempo ISO tal como viene en la transcripción


# ---------------------------------------------------------------------------
# Lectura confinada


def leer_transcripcion(
    path: "str | os.PathLike[str] | Path",
    *,
    raices: Iterable["str | os.PathLike[str] | Path"],
    max_bytes: int,
) -> bytes:
    """Lee una transcripción confinada a ``raices`` sin seguir enlaces finales."""

    original = Path(path).expanduser()
    if not original.name or original.name in {".", ".."}:
        raise AutoingestaError("TRANSCRIPT_OUTSIDE_ROOT", "ruta de transcripción inválida")
    # Se resuelve el directorio padre, no el último componente: así un enlace
    # simbólico final no se sigue y se detecta abajo con O_NOFOLLOW.
    candidato = canonical(original.parent) / original.name
    raices_resueltas = [canonical(raiz) for raiz in raices]
    if not any(
        candidato != raiz and is_relative_to(candidato, raiz) for raiz in raices_resueltas
    ):
        raise AutoingestaError(
            "TRANSCRIPT_OUTSIDE_ROOT",
            "la transcripción no está dentro de ninguna raíz permitida",
        )
    try:
        info = os.lstat(candidato)
    except FileNotFoundError as exc:
        raise AutoingestaError("TRANSCRIPT_MISSING", "la transcripción no existe") from exc
    if stat.S_ISLNK(info.st_mode):
        raise AutoingestaError("TRANSCRIPT_SYMLINK", "la transcripción es un enlace simbólico")
    try:
        fd = os.open(candidato, read_open_flags())
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AutoingestaError(
                "TRANSCRIPT_SYMLINK", "la transcripción es un enlace simbólico"
            ) from exc
        raise AutoingestaError(
            "TRANSCRIPT_UNREADABLE", f"no se puede abrir la transcripción: {exc.strerror}"
        ) from exc
    try:
        abierto = os.fstat(fd)
        if not stat.S_ISREG(abierto.st_mode):
            raise AutoingestaError(
                "TRANSCRIPT_NOT_REGULAR", "la transcripción no es un archivo regular"
            )
        if abierto.st_size > max_bytes:
            raise AutoingestaError(
                "TRANSCRIPT_TOO_LARGE", "la transcripción supera el tamaño máximo"
            )
        partes: List[bytes] = []
        restante = max_bytes + 1
        while restante > 0:
            bloque = os.read(fd, min(restante, 1024 * 1024))
            if not bloque:
                break
            partes.append(bloque)
            restante -= len(bloque)
        data = b"".join(partes)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise AutoingestaError("TRANSCRIPT_TOO_LARGE", "la transcripción supera el tamaño máximo")
    return data


# ---------------------------------------------------------------------------
# Normalización de Claude Code

# bash-* son las entradas del modo bash (!comando): su salida equivale a un
# tool_result y se descarta; el comando se conserva como una línea «! comando».
_PREFIJOS_ETIQUETA = (
    r"(?:system-[A-Za-z0-9_-]*|local-command[A-Za-z0-9_-]*|command-[A-Za-z0-9_-]*|bash-[A-Za-z0-9_-]*)"
)
_ETIQUETA_BLOQUE = re.compile(
    r"<(" + _PREFIJOS_ETIQUETA + r")(?:\s[^<>]*)?>.*?</\1\s*>", re.DOTALL
)
_ETIQUETA_SUELTA = re.compile(r"</?" + _PREFIJOS_ETIQUETA + r"(?:\s[^<>]*)?/?>")
_COMANDO_NOMBRE = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_COMANDO_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_BASH_ENTRADA = re.compile(r"<bash-input>(.*?)</bash-input>", re.DOTALL)


def _verdadero(valor: object) -> bool:
    return valor is True


def _texto_bloques(contenido: object, *, tipos_texto: Sequence[str] = ("text",)) -> List[str]:
    textos: List[str] = []
    if isinstance(contenido, str):
        return [contenido]
    if not isinstance(contenido, list):
        return textos
    for bloque in contenido:
        if isinstance(bloque, dict) and bloque.get("type") in tipos_texto:
            texto = bloque.get("text")
            if isinstance(texto, str):
                textos.append(texto)
    return textos


def _limpiar_usuario(texto: str) -> str:
    nombre = _COMANDO_NOMBRE.search(texto)
    argumentos = _COMANDO_ARGS.search(texto)
    comandos_bash = [" ".join(c.split()) for c in _BASH_ENTRADA.findall(texto) if c.strip()]
    limpio = _ETIQUETA_BLOQUE.sub("", texto)
    limpio = _ETIQUETA_SUELTA.sub("", limpio).strip()
    if comandos_bash:
        lineas_bash = "\n".join("! " + comando for comando in comandos_bash)
        limpio = (lineas_bash + ("\n\n" + limpio if limpio else "")).strip()
    if nombre is not None:
        comando = nombre.group(1).strip()
        if comando:
            if not comando.startswith("/"):
                comando = "/" + comando
            args = argumentos.group(1).strip() if argumentos is not None else ""
            linea = (comando + " " + args).strip()
            limpio = (linea + ("\n\n" + limpio if limpio else "")).strip()
    return limpio


def _texto_asistente(contenido: object) -> str:
    if isinstance(contenido, str):
        return contenido.strip()
    if not isinstance(contenido, list):
        return ""
    lineas: List[str] = []
    for bloque in contenido:
        if not isinstance(bloque, dict):
            continue
        tipo = bloque.get("type")
        if tipo == "text" and isinstance(bloque.get("text"), str):
            texto = bloque["text"].strip()
            if texto:
                lineas.append(texto)
        elif tipo == "tool_use":
            nombre = bloque.get("name")
            if not isinstance(nombre, str) or not nombre.strip():
                nombre = "desconocida"
            nombre = re.sub(r"[\s_*`]+", " ", nombre).strip()[:80] or "desconocida"
            lineas.append(f"_(usó la herramienta {nombre})_")
        # thinking, redacted_thinking, imágenes y cualquier otro bloque se descartan.
    return "\n\n".join(lineas)


def turnos_claude_code(data: bytes) -> List[Turno]:
    """Convierte un JSONL de Claude Code en turnos usuario/asistente limpios."""

    turnos: List[Turno] = []
    for linea in data.splitlines():
        linea = linea.strip()
        if not linea:
            continue
        try:
            entrada = json.loads(linea.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(entrada, dict):
            continue
        tipo = entrada.get("type")
        if tipo not in {"user", "assistant"}:
            continue
        if (
            _verdadero(entrada.get("isSidechain"))
            or _verdadero(entrada.get("isMeta"))
            or _verdadero(entrada.get("isCompactSummary"))
        ):
            continue
        mensaje = entrada.get("message")
        if not isinstance(mensaje, dict):
            continue
        marca = entrada.get("timestamp")
        marca = marca if isinstance(marca, str) and len(marca) <= 64 else None
        contenido = mensaje.get("content")
        if tipo == "user":
            texto = _limpiar_usuario("\n\n".join(t for t in _texto_bloques(contenido) if t))
            if not texto:
                continue
            turnos.append(Turno("usuario", texto, marca))
        else:
            texto = _texto_asistente(contenido)
            if not texto:
                continue
            if turnos and turnos[-1].rol == "asistente":
                previo = turnos[-1]
                turnos[-1] = Turno("asistente", previo.texto + "\n\n" + texto, previo.marca or marca)
            else:
                turnos.append(Turno("asistente", texto, marca))
    return turnos


def turnos_antigravity(data: bytes) -> List[Turno]:
    """Lee solo texto explícito. El resto incluye contexto del IDE y herramientas."""

    turnos: List[Turno] = []
    for linea in data.splitlines():
        try:
            paso = json.loads(linea)
        except (ValueError, RecursionError):
            continue
        if not isinstance(paso, dict) or paso.get("status") != "DONE":
            continue
        texto = paso.get("content")
        if not isinstance(texto, str):
            continue
        marca = paso.get("created_at")
        marca = marca if isinstance(marca, str) and len(marca) <= 64 else None
        origen = (paso.get("type"), paso.get("source"))
        if origen == ("USER_INPUT", "USER_EXPLICIT"):
            # Los metadatos pueden incluir archivos abiertos y contexto privado.
            texto = texto.partition("<ADDITIONAL_METADATA>")[0]
            if "<USER_REQUEST>" in texto:
                texto = texto.partition("<USER_REQUEST>")[2].partition("</USER_REQUEST>")[0]
            elif texto.lstrip().startswith("<"):
                continue
            if texto.strip():
                turnos.append(Turno("usuario", texto.strip(), marca))
        elif origen == ("PLANNER_RESPONSE", "MODEL") and texto.strip() and turnos:
            if turnos[-1].rol == "asistente":
                previo = turnos.pop()
                texto = previo.texto + "\n\n" + texto.strip()
                marca = previo.marca or marca
            turnos.append(Turno("asistente", texto.strip(), marca))
    return turnos


def metadatos_claude_code(data: bytes) -> Dict[str, str]:
    """Devuelve ``sessionId`` y ``cwd`` de la primera entrada que los tenga."""

    resultado: Dict[str, str] = {}
    for linea in data.splitlines():
        if len(resultado) == 2:
            break
        try:
            entrada = json.loads(linea.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(entrada, dict):
            continue
        for origen, destino in (("sessionId", "session_id"), ("cwd", "cwd")):
            valor = entrada.get(origen)
            if destino not in resultado and isinstance(valor, str) and valor:
                resultado[destino] = valor
    return resultado


# ---------------------------------------------------------------------------
# Redacción


def _luhn_valido(digitos: str) -> bool:
    total = 0
    for indice, caracter in enumerate(reversed(digitos)):
        valor = ord(caracter) - 48
        if indice % 2 == 1:
            valor *= 2
            if valor > 9:
                valor -= 9
        total += valor
    return total % 10 == 0


def _marcador(tipo: str) -> str:
    return f"[REDACTADO:{tipo}]"


_PATRONES_DIRECTOS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    (
        "clave_privada",
        re.compile(
            # Sin línea END (pegada a medias o recortada) se redacta hasta el final del turno.
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|.*\Z)",
            re.DOTALL,
        ),
    ),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]+")),
    ("api_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{16,}|\bgithub_pat_[A-Za-z0-9_]{16,}")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{8,}")),
    ("api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("api_key", re.compile(r"\b[rsp]k_(?:live|test)_[A-Za-z0-9]{10,}")),
)

# Credenciales en URL (esquema://usuario:contraseña@host): solo se redacta la contraseña.
_URL_CREDENCIAL = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]+:)([^\s/@]+)(@)")

_LINEA_ENTORNO = re.compile(
    r"^([ \t]*(?:export[ \t]+)?)([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*)=([^\n]*\S[^\n]*)$",
    re.MULTILINE,
)
# La clave puede ir entre comillas (JSON, YAML); un valor entre comillas se
# redacta entero, hasta la comilla de cierre.
_CLAVE_VALOR = re.compile(
    r"(?i)(?<![\w-])([\"']?)([\w-]*(?:password|contraseña|clave|secret|token|api[_-]?key)[\w-]*)\1"
    r"([ \t]*[:=][ \t]*)(?:\"([^\"\n]*)\"|'([^'\n]*)'|([^\s\"'`,;]+))"
)
_TARJETA = re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d])")


def redactar(texto: str) -> Tuple[str, Dict[str, int]]:
    """Reemplaza secretos conocidos por ``[REDACTADO:<tipo>]``. Es determinista."""

    conteos: Dict[str, int] = {}

    def contar(tipo: str) -> None:
        conteos[tipo] = conteos.get(tipo, 0) + 1

    for tipo, patron in _PATRONES_DIRECTOS:
        def reemplazo(_coincidencia: "re.Match[str]", tipo: str = tipo) -> str:
            contar(tipo)
            return _marcador(tipo)

        texto = patron.sub(reemplazo, texto)

    def entorno(coincidencia: "re.Match[str]") -> str:
        valor = coincidencia.group(3).strip()
        if valor.startswith("[REDACTADO:"):
            return coincidencia.group(0)
        contar("variable_secreta")
        return coincidencia.group(1) + coincidencia.group(2) + "=" + _marcador("variable_secreta")

    texto = _LINEA_ENTORNO.sub(entorno, texto)

    def url(coincidencia: "re.Match[str]") -> str:
        contar("credencial_url")
        return coincidencia.group(1) + _marcador("credencial_url") + coincidencia.group(3)

    texto = _URL_CREDENCIAL.sub(url, texto)

    def clave_valor(coincidencia: "re.Match[str]") -> str:
        if coincidencia.group(4) is not None:
            comilla, valor = '"', coincidencia.group(4)
        elif coincidencia.group(5) is not None:
            comilla, valor = "'", coincidencia.group(5)
        else:
            comilla, valor = "", coincidencia.group(6)
        if not valor.strip() or valor.startswith("[REDACTADO"):
            return coincidencia.group(0)
        contar("secreto")
        return (
            coincidencia.group(1)
            + coincidencia.group(2)
            + coincidencia.group(1)
            + coincidencia.group(3)
            + comilla
            + _marcador("secreto")
            + comilla
        )

    texto = _CLAVE_VALOR.sub(clave_valor, texto)

    def tarjeta(coincidencia: "re.Match[str]") -> str:
        digitos = re.sub(r"[ -]", "", coincidencia.group(0))
        if 13 <= len(digitos) <= 19 and _luhn_valido(digitos):
            contar("tarjeta")
            return _marcador("tarjeta")
        return coincidencia.group(0)

    texto = _TARJETA.sub(tarjeta, texto)
    return texto, dict(sorted(conteos.items()))


def redactar_turnos(turnos: Sequence[Turno]) -> Tuple[List[Turno], Dict[str, int]]:
    total: Dict[str, int] = {}
    resultado: List[Turno] = []
    for turno in turnos:
        texto, conteos = redactar(turno.texto)
        for tipo, cantidad in conteos.items():
            total[tipo] = total.get(tipo, 0) + cantidad
        resultado.append(Turno(turno.rol, texto, turno.marca))
    return resultado, dict(sorted(total.items()))


# ---------------------------------------------------------------------------
# Exclusiones y prefiltro


def normalizar_frase(texto: str) -> str:
    descompuesto = unicodedata.normalize("NFKD", texto)
    sin_tildes = "".join(c for c in descompuesto if not unicodedata.combining(c))
    return " ".join(sin_tildes.casefold().split())


def pide_exclusion(turnos: Sequence[Turno]) -> bool:
    for turno in turnos:
        if turno.rol != "usuario":
            continue
        normalizado = normalizar_frase(turno.texto)
        if any(frase in normalizado for frase in FRASES_EXCLUSION):
            return True
    return False


def excluido_por_archivo(cwd: "str | os.PathLike[str] | Path | None", home: "str | None") -> bool:
    """Busca ``.segundo-cerebro-ignorar`` en ``cwd`` y sus ancestros hasta ``home``."""

    if not cwd:
        return False
    actual = canonical(cwd)
    tope = canonical(home) if home else None
    if tope is not None and not is_relative_to(actual, tope):
        tope = None
    for directorio in (actual, *actual.parents):
        try:
            if os.path.lexists(directorio / ARCHIVO_IGNORAR):
                return True
        except OSError:
            pass
        if tope is not None and directorio == tope:
            break
    return False


def excluido_por_proyecto(
    cwd: "str | os.PathLike[str] | Path | None",
    excluidos: Sequence[str],
    home: "str | None" = None,
    *,
    sin_mayusculas: bool = False,
) -> bool:
    """True si ``cwd`` coincide con un patrón de ``proyectos_excluidos``.

    ``sin_mayusculas`` compara sin distinguir mayúsculas (rutas de Windows) y
    acepta ``\\`` como separador en los patrones (``~\\clientes\\x``).
    """

    import fnmatch

    if not cwd or not excluidos:
        return False
    ruta = canonical(cwd)

    def plegar(texto: str) -> str:
        return texto.casefold() if sin_mayusculas else texto

    nombre = plegar(ruta.name)
    for patron in excluidos:
        if not patron:
            continue
        if sin_mayusculas:
            patron = patron.replace("\\", "/")
        if patron.startswith("~") and home:
            patron_ruta = home.rstrip("/\\") + patron[1:]
        else:
            patron_ruta = os.path.expanduser(patron)
        if nombre == plegar(patron) or fnmatch.fnmatchcase(nombre, plegar(patron)):
            return True
        if os.sep in patron_ruta or "/" in patron_ruta:
            objetivo = canonical(patron_ruta) if not any(c in patron_ruta for c in "*?[") else None
            if objetivo is not None and plegar(str(ruta)) == plegar(str(objetivo)):
                return True
            if fnmatch.fnmatchcase(plegar(str(ruta)), plegar(patron_ruta)):
                return True
    return False


def pasa_prefiltro(turnos: Sequence[Turno], *, min_turnos_usuario: int, min_caracteres_usuario: int) -> bool:
    usuarios = [turno for turno in turnos if turno.rol == "usuario"]
    caracteres = sum(len(turno.texto) for turno in usuarios)
    return len(usuarios) >= min_turnos_usuario and caracteres >= min_caracteres_usuario


# ---------------------------------------------------------------------------
# Render


def _fecha(marca: Optional[str]) -> Optional[datetime]:
    if not marca:
        return None
    texto = marca.strip()
    if texto.endswith("Z") or texto.endswith("z"):
        texto = texto[:-1] + "+00:00"
    try:
        valor = datetime.fromisoformat(texto)
    except ValueError:
        # Python 3.9 no admite fracciones de longitud arbitraria.
        coincidencia = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(.*)$", texto)
        if coincidencia is None:
            return None
        try:
            valor = datetime.fromisoformat(coincidencia.group(1) + coincidencia.group(2))
        except ValueError:
            return None
    if valor.tzinfo is None:
        valor = valor.replace(tzinfo=timezone.utc)
    return valor.astimezone(timezone.utc)


def iso_utc(valor: datetime) -> str:
    return valor.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def limites_temporales(turnos: Sequence[Turno]) -> Tuple[Optional[str], Optional[str]]:
    fechas = [f for f in (_fecha(t.marca) for t in turnos) if f is not None]
    if not fechas:
        return None, None
    return iso_utc(min(fechas)), iso_utc(max(fechas))


def _linea_segura(texto: str) -> str:
    return " ".join(texto.split())


def _render(
    turnos: Sequence[Turno],
    *,
    session_id: str,
    parte: int,
    proyecto: str,
    capturado: str,
    proveedor: str,
) -> bytes:
    inicio, fin = limites_temporales(turnos)
    nombre = "Google Antigravity" if proveedor == "antigravity" else "Claude Code"
    proyecto_linea = _linea_segura(proyecto) or "desconocido"
    fecha_titulo = (inicio or capturado)[:10]
    lineas = [
        "---",
        "type: source",
        "source_kind: conversation",
        f"proveedor: {proveedor}",
        f"session_id: {json.dumps(session_id, ensure_ascii=False)}",
        f"parte: {parte}",
        f"proyecto: {json.dumps(proyecto_linea, ensure_ascii=False)}",
    ]
    if inicio is not None:
        lineas.append(f"inicio: {inicio}")
    if fin is not None:
        lineas.append(f"fin: {fin}")
    lineas.extend(
        [
            f"capturado: {capturado[:10]}",
            f"turnos: {len(turnos)}",
            f"normalizador: {NORMALIZADOR}",
            "---",
            "",
            f"# Conversación con {nombre}: {proyecto_linea}, {fecha_titulo} (parte {parte})",
            "",
        ]
    )
    for turno in turnos:
        etiqueta = "Usuario" if turno.rol == "usuario" else "Asistente"
        fecha = _fecha(turno.marca)
        encabezado = f"## {etiqueta}" + (f" · {fecha.strftime('%H:%M')}" if fecha is not None else "")
        lineas.append(encabezado)
        lineas.append(turno.texto.replace("\r\n", "\n").replace("\r", "\n").strip())
        lineas.append("")
    return ("\n".join(lineas).rstrip("\n") + "\n").encode("utf-8")


def render_markdown(
    turnos: Sequence[Turno],
    *,
    session_id: str,
    parte: int,
    proyecto: str,
    capturado: str,
    max_bytes: int,
    proveedor: str = "claude-code",
) -> bytes:
    """Genera el Markdown de una parte; recorta turnos largos si hace falta.

    ``capturado`` es una fecha o marca ISO (se usan sus diez primeros caracteres).
    Lanza ``CONVERSATION_TOO_LARGE`` si ni recortando cabe en ``max_bytes``.
    """

    actuales = list(turnos)
    datos = _render(
        actuales, session_id=session_id, parte=parte, proyecto=proyecto, capturado=capturado, proveedor=proveedor
    )
    if len(datos) <= max_bytes:
        return datos
    # Primero se recortan los turnos del asistente y, si no basta, los del
    # usuario (por ejemplo, un registro pegado), siempre de mayor a menor.
    candidatos = [
        indice
        for rol in ("asistente", "usuario")
        for indice in sorted(
            (
                i
                for i, turno in enumerate(actuales)
                if turno.rol == rol and len(turno.texto) > LIMITE_TURNO_RECORTADO
            ),
            key=lambda i: (-len(actuales[i].texto), i),
        )
    ]
    for indice in candidatos:
        turno = actuales[indice]
        actuales[indice] = Turno(
            turno.rol, turno.texto[:LIMITE_TURNO_RECORTADO].rstrip() + " " + MARCA_RECORTE, turno.marca
        )
        datos = _render(
            actuales, session_id=session_id, parte=parte, proyecto=proyecto, capturado=capturado, proveedor=proveedor
        )
        if len(datos) <= max_bytes:
            return datos
    raise AutoingestaError(
        "CONVERSATION_TOO_LARGE", "la conversación normalizada supera el tamaño máximo"
    )
