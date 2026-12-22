"""Adaptador de los hooks nativos de Antigravity para Windows y su instalación."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from .conversation import AutoingestaError, excluido_por_archivo, excluido_por_proyecto
from .json_utils import strict_json_loads
from .paths import canonical
from .rutas_windows import perfil_de_ruta, ruta_a_windows, ruta_desde_windows

HOSTS = ("antigravity", "antigravity-ide", "antigravity-cli")
NOMBRE_HOOK = "segundo-cerebro-autoingesta"
RUTA_LOG = Path(".system_generated/logs/transcript.jsonl")


def id_transcripcion(ruta: Path, raices: Sequence[Path], sesion: Optional[str]) -> str:
    """Vincula el UUID a su archivo exacto, también al recapturar y en la CLI."""

    if ruta.is_absolute() and len(ruta.parents) >= 4:
        carpeta = ruta.parents[2].name
        if re.fullmatch(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", carpeta):
            if sesion is None or carpeta == sesion:
                if any(ruta == raiz / carpeta / RUTA_LOG and canonical(ruta.parent) == ruta.parent
                       for raiz in raices):
                    return carpeta
    raise AutoingestaError("INVALID_TRANSCRIPT_PATH", "la transcripción no corresponde al UUID de Antigravity")


def excluir_espacio(cwd: Optional[str], espacios: Any, config: Mapping[str, Any],
                    env: Mapping[str, str], prefijo: str) -> Optional[str]:
    """Basta una carpeta excluida o inaccesible para omitir toda la conversación."""

    if not isinstance(espacios, list) or any(not isinstance(r, str) or not r for r in espacios):
        return "espacios_invalidos"
    patrones = [ruta_desde_windows(p, environ=env) for p in config["proyectos_excluidos"]]
    for original in set(espacios + ([cwd] if cwd else [])):
        ruta = Path(ruta_desde_windows(original, environ=env))
        if not ruta.is_absolute() or not ruta.is_dir():
            return "ruta_sin_equivalente"
        real = canonical(ruta)
        if any(p.casefold().startswith(prefijo) for p in real.parts):
            return "ejecutor"
        home = perfil_de_ruta(str(real)) or env.get("HOME")
        if excluido_por_archivo(real, home):
            return "archivo"
        if excluido_por_proyecto(real, patrones, home, sin_mayusculas=True):
            return "proyecto"
    return None


def preparar_hook(perfil: Path, cli: Path, vault: str, montaje: Optional[str]) -> dict:
    """El primer consentimiento vive en el hook del usuario, nunca en un proyecto."""

    puente = perfil / "AppData/Local/Programs/segundo-cerebro-puente/python3.exe"
    exe = ruta_a_windows(puente, montaje=montaje)
    script = ruta_a_windows(cli, montaje=montaje)
    if not exe or not script or not puente.is_file():
        raise AutoingestaError("AGENT_WINDOWS_UNAVAILABLE",
                               "instala el puente python3 del anexo F y el núcleo en un disco de Windows")
    # cmd /c expande % incluso entre comillas y ! con expansión diferida.
    if any(re.search(r'["%!\x00-\x1f]', valor) for valor in (exe, script, vault)):
        raise AutoingestaError("AGENT_PATH_NOT_SUPPORTED", "ruta incompatible con cmd.exe")
    comando = (f'set "CLAUDE_OBSIDIAN_AUTOINGESTA=1" && set "CLAUDE_OBSIDIAN_VAULT={vault}"'
               f' && "{exe}" "{script}" hook capture-session')
    return {"Stop": [{"type": "command", "command": comando, "timeout": 30}]}


def instalar_hook(perfil: Path, hook: dict) -> dict:
    """Conserva los otros hooks y no sustituye una instalación distinta."""

    from .autoingesta import _asegurar_directorio, escribir_atomico, leer_acotado

    carpeta = perfil
    for nombre in (".gemini", "config"):
        carpeta = carpeta / nombre
        _asegurar_directorio(carpeta, crear=True)
    destino = carpeta / "hooks.json"
    anterior = leer_acotado(destino)
    try:
        datos = strict_json_loads(anterior.decode("utf-8-sig")) if anterior is not None else {}
    except (ValueError, RecursionError) as exc:
        raise AutoingestaError("INVALID_HOOK_CONFIG", "hooks.json no es JSON válido") from exc
    if not isinstance(datos, dict):
        raise AutoingestaError("INVALID_HOOK_CONFIG", "hooks.json debe ser un objeto")
    if NOMBRE_HOOK in datos:
        if datos[NOMBRE_HOOK] != hook:
            raise AutoingestaError("HOOK_CONFLICT", f"revisa la entrada existente {NOMBRE_HOOK} en hooks.json")
        return {"instalado": True, "modificado": False}
    datos[NOMBRE_HOOK] = hook
    copia = None
    if anterior is not None:
        copia = "hooks.json.antes-autoingesta-" + uuid.uuid4().hex
        escribir_atomico(carpeta, copia, anterior)
    if leer_acotado(destino) != anterior:
        raise AutoingestaError("HOOK_CONFLICT", "hooks.json cambió durante la instalación")
    escribir_atomico(carpeta, destino.name, (json.dumps(datos, ensure_ascii=False, indent=2) + "\n").encode())
    return {"instalado": True, "modificado": True, "copia": copia}
