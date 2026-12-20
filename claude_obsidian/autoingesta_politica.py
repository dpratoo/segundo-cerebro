"""Aprobación determinista por política para la autoingesta.

Una política sustituye la revisión humana del plan solo para paquetes
``ingest`` que crean una fuente bajo ``.raw/conversaciones/``, crean notas
acotadas y únicamente anexan a páginas existentes. La evaluación es una función
pura de la política, su hash, el paquete congelado, el informe de
``inspect_workflow`` y el contenido anterior de las páginas reemplazadas.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .json_utils import strict_json_loads
from .lint_engine import _parse_frontmatter
from .page_schema import ROUTABLE_TYPES
from .transaction import TransactionValidationError

POLICY_SCHEMA = 'claude-obsidian.autoingesta-policy.v1'
MAX_POLICY_BYTES = 1024 * 1024
_LEDGERS = ('wiki/meta/ledgers/source-ledger.json', 'wiki/meta/ledgers/claim-ledger.json')
_COUPLED = ('wiki/index.md', 'wiki/log.md', 'wiki/hot.md')
_ENGINE_MANAGED = frozenset({'.raw/.manifest.json', '.vault-meta/address-counter.txt'})
_HEADER = re.compile(r'\A---\r?\n.*?\r?\n---(?:\r?\n|$)', re.S)
_OPERACIONES_PERMITIDAS = frozenset({'ingest'})
_CAMPOS_LEDGER = {'wiki/meta/ledgers/source-ledger.json': 'sources',
                  'wiki/meta/ledgers/claim-ledger.json': 'claims'}
# operation_id del ejecutor: autoingesta-<id del elemento>[-r<n>] (sufijo de reintento).
OPERACION_AUTOINGESTA = re.compile(r'^autoingesta-([0-9a-f]{24})(?:-r([1-9][0-9]{0,2}))?$')
# Claves del frontmatter que una ampliación puede actualizar.
_CLAVES_ACTUALIZABLES = ('updated:',)

_DEFAULT_POLICY: Dict[str, Any] = {
    'schema': POLICY_SCHEMA,
    'operaciones': ['ingest'],
    'max_paginas_nuevas': 12,
    'max_bytes_pagina': 65536,
    # Solo tipos enrutables (page_schema.ROUTABLE_TYPES): las decisiones se
    # escriben como concept y las personas, organizaciones y proyectos como entity.
    'tipos_permitidos': ['concept', 'entity', 'question', 'session', 'source'],
    'prefijo_raw': '.raw/conversaciones/',
    'permitir_anexar': True,
}


def politica_por_defecto() -> Dict[str, Any]:
    """Devuelve una copia de la política por defecto que escribe ``autoingesta activar``."""
    return copy.deepcopy(_DEFAULT_POLICY)


def approval_basis(politica_sha: str) -> Dict[str, str]:
    """Base de aprobación exacta que el paquete debe declarar."""
    return {'kind': 'policy', 'policy_schema': POLICY_SCHEMA, 'policy_sha256': politica_sha}


def _invalid(message: str) -> TransactionValidationError:
    return TransactionValidationError('INVALID_AUTOINGESTA_POLICY', message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validar_politica(politica: Any) -> Dict[str, Any]:
    """Valida el esquema de la política; las claves desconocidas se toleran."""
    if not isinstance(politica, dict):
        raise _invalid('la política debe ser un objeto JSON')
    if politica.get('schema') != POLICY_SCHEMA:
        raise _invalid(f'la política debe declarar schema={POLICY_SCHEMA!r}')
    operaciones = politica.get('operaciones')
    if (not isinstance(operaciones, list) or not operaciones
            or any(not isinstance(item, str) or not item for item in operaciones)):
        raise _invalid('operaciones debe ser una lista no vacía de textos')
    if set(operaciones) - _OPERACIONES_PERMITIDAS:
        raise _invalid('operaciones solo admite ingest')
    if not _is_int(politica.get('max_paginas_nuevas')) or politica['max_paginas_nuevas'] < 0:
        raise _invalid('max_paginas_nuevas debe ser un entero no negativo')
    if not _is_int(politica.get('max_bytes_pagina')) or politica['max_bytes_pagina'] <= 0:
        raise _invalid('max_bytes_pagina debe ser un entero positivo')
    tipos = politica.get('tipos_permitidos')
    if not isinstance(tipos, list) or any(not isinstance(item, str) for item in tipos):
        raise _invalid('tipos_permitidos debe ser una lista de textos')
    prefijo = politica.get('prefijo_raw')
    if (not isinstance(prefijo, str) or not prefijo.startswith('.raw/') or not prefijo.endswith('/')
            or len(prefijo) <= len('.raw/') or '\\' in prefijo
            or any(part in {'', '.', '..'} for part in prefijo[:-1].split('/'))):
        raise _invalid('prefijo_raw debe ser un directorio relativo bajo .raw/ terminado en /')
    if not isinstance(politica.get('permitir_anexar'), bool):
        raise _invalid('permitir_anexar debe ser booleano')
    return politica


def cargar_politica(path: Path | str) -> Tuple[Dict[str, Any], str]:
    """Lee la política sin seguir enlaces simbólicos y devuelve (política, sha256 de sus bytes)."""
    target = Path(path)
    try:
        info = os.lstat(target)
    except OSError as exc:
        raise _invalid(f'no se puede leer la política: {exc.strerror or exc}') from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise _invalid('la política debe ser un archivo regular, no un enlace simbólico')
    if info.st_size > MAX_POLICY_BYTES:
        raise _invalid('la política supera el tamaño máximo permitido')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        descriptor = os.open(target, flags)
        with os.fdopen(descriptor, 'rb') as handle:
            data = handle.read(MAX_POLICY_BYTES + 1)
    except OSError as exc:
        raise _invalid(f'no se puede leer la política: {exc.strerror or exc}') from exc
    if len(data) > MAX_POLICY_BYTES:
        raise _invalid('la política supera el tamaño máximo permitido')
    try:
        documento = strict_json_loads(data.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _invalid('la política no es JSON estricto UTF-8 válido') from exc
    return validar_politica(documento), hashlib.sha256(data).hexdigest()


def _cuerpo(texto: str) -> str:
    return _HEADER.sub('', texto.replace('\r\n', '\n'), count=1).lstrip()


def _frontmatter_lineas(texto: str) -> List[str]:
    coincidencia = _HEADER.match(texto.replace('\r\n', '\n'))
    if coincidencia is None:
        return []
    return [linea.rstrip() for linea in coincidencia.group(0).split('\n')[1:-1]
            if linea.strip() and linea.strip() != '---']


def _es_subsecuencia(previas: List[str], nuevas: List[str]) -> bool:
    restantes = iter(nuevas)
    return all(any(linea == nueva for nueva in restantes) for linea in previas)


def _conserva_frontmatter(anterior: str, nuevo: str) -> bool:
    """Las líneas del frontmatter anterior siguen, en orden, en el nuevo (solo se insertan)."""
    previas = [linea for linea in _frontmatter_lineas(anterior)
               if not linea.lstrip().startswith(_CLAVES_ACTUALIZABLES)]
    return _es_subsecuencia(previas, _frontmatter_lineas(nuevo))


def _solo_anexa(anterior: str, nuevo: str) -> bool:
    """El cuerpo nuevo es el anterior seguido de un salto de línea y texto añadido."""
    previo = _cuerpo(anterior).rstrip()
    cuerpo = _cuerpo(nuevo)
    if not previo or cuerpo.rstrip() == previo:
        return True
    return cuerpo.startswith(previo + '\n')


def _solo_inserta_lineas(anterior: str, nuevo: str) -> bool:
    """Cada línea no vacía del cuerpo anterior sigue, en el mismo orden, en el nuevo."""
    previas = [linea.rstrip() for linea in _cuerpo(anterior).split('\n') if linea.strip()]
    nuevas = [linea.rstrip() for linea in _cuerpo(nuevo).split('\n') if linea.strip()]
    return _es_subsecuencia(previas, nuevas)


def _registro_conserva(anterior: bytes, nuevo: str, campo: str) -> bool:
    """Un registro solo añade entradas: las anteriores se conservan idénticas."""
    try:
        previo = strict_json_loads(anterior.decode('utf-8'))
        actual = strict_json_loads(nuevo)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    if not isinstance(previo, dict) or not isinstance(actual, dict):
        return False
    if previo.get('schema') != actual.get('schema'):
        return False
    entradas_previas = previo.get(campo)
    entradas = actual.get(campo)
    if not isinstance(entradas_previas, dict) or not isinstance(entradas, dict):
        return False
    return all(clave in entradas and entradas[clave] == valor for clave, valor in entradas_previas.items())


def _tipo_frontmatter(texto: str) -> Optional[str]:
    frontmatter = _parse_frontmatter(texto.replace('\r\n', '\n'))
    if not frontmatter.present or 'type' in frontmatter.duplicate_fields:
        return None
    valor = frontmatter.values.get('type')
    return valor if isinstance(valor, str) else None


def _catalogos(frozen: Mapping[str, Any]) -> List[str]:
    workflow = frozen.get('workflow', {})
    catalogs = workflow.get('catalogs', ['wiki/index.md']) if isinstance(workflow, dict) else []
    if not isinstance(catalogs, list):
        return []
    return [item for item in catalogs if isinstance(item, str)]


def _anterior_verificado(path: str, anteriores: Mapping[str, Optional[bytes]],
                         expected: Mapping[str, Any], motivos: List[str]) -> Optional[bytes]:
    anterior = anteriores.get(path)
    if anterior is None or hashlib.sha256(anterior).hexdigest() != expected.get(path):
        motivos.append(f'{path}: no se pudo verificar el contenido anterior contra expected_hashes')
        return None
    return anterior


def _texto(anterior: bytes, path: str, motivos: List[str]) -> Optional[str]:
    try:
        return anterior.decode('utf-8')
    except UnicodeDecodeError:
        motivos.append(f'{path}: el contenido anterior no es UTF-8')
        return None


def _comprobar_elemento(frozen_bundle: Mapping[str, Any], writes: Mapping[str, Mapping[str, Any]],
                        elemento: Optional[Mapping[str, Any]], motivos: List[str]) -> None:
    """Vincula el paquete con el elemento del ejecutor: operation_id, destino y hash de la fuente."""
    operation_id = frozen_bundle.get('operation_id')
    coincidencia = OPERACION_AUTOINGESTA.match(operation_id) if isinstance(operation_id, str) else None
    if coincidencia is None:
        motivos.append('operation_id debe ser autoingesta-<id del elemento> (con sufijo -r<n> opcional)')
        return
    if elemento is None:
        motivos.append(f'operation_id {operation_id!r} no corresponde a ningún elemento en procesamiento')
        return
    if elemento.get('id') != coincidencia.group(1):
        motivos.append('operation_id no corresponde al elemento en procesamiento')
    destino = elemento.get('destino_raw')
    sha_fuente = elemento.get('sha256_markdown')
    fuentes = [p for p in writes if p.startswith('.raw/') and p != '.raw/.manifest.json']
    if fuentes != [destino]:
        motivos.append(f'el paquete debe crear exactamente una fuente en .raw/, en {destino!r}')
        return
    contenido = writes[destino].get('content')
    if not isinstance(contenido, str) or hashlib.sha256(contenido.encode('utf-8')).hexdigest() != sha_fuente:
        motivos.append(f'{destino}: la fuente no coincide con la conversación capturada (sha256)')


def evaluar_politica(politica: Mapping[str, Any], politica_sha: str, frozen_bundle: Mapping[str, Any],
                     report: Mapping[str, Any], *,
                     anteriores: Optional[Mapping[str, Optional[bytes]]] = None,
                     comprobar_anexado: bool = True,
                     elemento: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Decide de forma pura y determinista si la política aprueba el plan inspeccionado.

    ``anteriores`` contiene los bytes actuales de cada ruta de ``wiki/`` que el
    paquete reemplaza; deben coincidir con su ``expected_hashes``, así el motor
    vuelve a fijar ese mismo contenido bajo su bloqueo. ``comprobar_anexado``
    solo se desactiva al repetir una operación ya completada, que no escribe.
    ``elemento`` son los metadatos del elemento del ejecutor al que corresponde
    el ``operation_id``; sin él, el paquete se rechaza.
    """
    from .workflow import selected_page_candidates

    motivos: List[str] = []
    operation = frozen_bundle.get('operation_type')
    if operation not in politica.get('operaciones', []) or operation not in _OPERACIONES_PERMITIDAS:
        motivos.append(f'la operación {operation!r} no está permitida por la política')
    if frozen_bundle.get('approval_basis') != approval_basis(politica_sha):
        motivos.append('approval_basis no coincide con la política vigente')
    if not report.get('workflow_complete'):
        motivos.append('el flujo de trabajo no está completo')

    raw_writes = frozen_bundle.get('writes')
    writes: Dict[str, Mapping[str, Any]] = {}
    if isinstance(raw_writes, list):
        for write in raw_writes:
            if isinstance(write, dict) and isinstance(write.get('path'), str):
                writes[write['path']] = write
    expected = frozen_bundle.get('expected_hashes')
    expected = expected if isinstance(expected, dict) else {}
    anteriores = anteriores or {}

    prefijo = politica.get('prefijo_raw', '')
    for path, write in writes.items():
        if path.startswith('.raw/'):
            if not path.startswith(prefijo) or write.get('mode') != 'create':
                motivos.append(f'{path}: las fuentes solo se crean bajo {prefijo}')
    _comprobar_elemento(frozen_bundle, writes, elemento, motivos)

    catalogs = _catalogos(frozen_bundle)
    candidates, selected = selected_page_candidates(writes, catalogs)
    for path in candidates:
        if path not in selected:
            motivos.append(f'{path}: la página no usa una ruta canónica visible')
    tipos = set(politica.get('tipos_permitidos', [])) & set(ROUTABLE_TYPES)
    nuevas = [p for p in selected if writes[p].get('mode') == 'create']
    if len(nuevas) > politica.get('max_paginas_nuevas', 0):
        motivos.append(f'{len(nuevas)} páginas nuevas superan el máximo de {politica.get("max_paginas_nuevas")}')
    anexadas = set()
    for path in selected:
        write = writes[path]
        contenido = write.get('content')
        if not isinstance(contenido, str):
            motivos.append(f'{path}: el contenido debe estar congelado como texto')
            continue
        if len(contenido.encode('utf-8')) > politica.get('max_bytes_pagina', 0):
            motivos.append(f'{path}: la página supera {politica.get("max_bytes_pagina")} bytes')
        tipo = _tipo_frontmatter(contenido)
        if tipo not in tipos:
            motivos.append(f'{path}: el tipo {tipo!r} no está permitido por la política')
        if write.get('mode') != 'replace':
            continue
        if not politica.get('permitir_anexar'):
            motivos.append(f'{path}: la política no permite reemplazar páginas existentes')
            continue
        if not comprobar_anexado:
            anexadas.add(path)
            continue
        anterior = _anterior_verificado(path, anteriores, expected, motivos)
        texto = _texto(anterior, path, motivos) if anterior is not None else None
        if texto is None:
            continue
        if not _solo_anexa(texto, contenido):
            motivos.append(f'{path}: el reemplazo no se limita a anexar al cuerpo anterior')
            continue
        if not _conserva_frontmatter(texto, contenido):
            motivos.append(f'{path}: el reemplazo modifica el frontmatter anterior')
            continue
        anexadas.add(path)

    # Catálogos (incluido wiki/index.md): solo se insertan líneas; el texto anterior se conserva.
    catalogos_ok = set()
    for path in sorted(set(catalogs) | {'wiki/index.md'}):
        write = writes.get(path)
        if write is None:
            continue
        contenido = write.get('content')
        if not isinstance(contenido, str):
            motivos.append(f'{path}: el contenido debe estar congelado como texto')
            continue
        if len(contenido.encode('utf-8')) > politica.get('max_bytes_pagina', 0):
            motivos.append(f'{path}: el catálogo supera {politica.get("max_bytes_pagina")} bytes')
        if write.get('mode') != 'replace':
            catalogos_ok.add(path)
            continue
        if not comprobar_anexado:
            catalogos_ok.add(path)
            continue
        anterior = _anterior_verificado(path, anteriores, expected, motivos)
        texto = _texto(anterior, path, motivos) if anterior is not None else None
        if texto is None:
            continue
        if not _solo_inserta_lineas(texto, contenido) or not _conserva_frontmatter(texto, contenido):
            motivos.append(f'{path}: el catálogo solo admite añadir líneas, sin cambiar ni quitar las existentes')
            continue
        catalogos_ok.add(path)

    # Registros: las entradas anteriores se conservan idénticas.
    for path, campo in _CAMPOS_LEDGER.items():
        write = writes.get(path)
        if write is None or write.get('mode') != 'replace' or not comprobar_anexado:
            continue
        contenido = write.get('content')
        anterior = _anterior_verificado(path, anteriores, expected, motivos)
        if anterior is None:
            continue
        if not isinstance(contenido, str) or not _registro_conserva(anterior, contenido, campo):
            motivos.append(f'{path}: el registro solo admite añadir entradas; las anteriores deben quedar idénticas')

    for path in writes:
        if path == 'wiki/overview.md' or (path.startswith('wiki/meta/') and path not in _LEDGERS):
            motivos.append(f'{path}: la política no permite escribir en overview ni en wiki/meta')
    # wiki/hot.md es contexto reciente acotado y se reescribe en cada ingesta;
    # wiki/log.md lo valida inspect_workflow (conserva el historial).
    permitidos_replace = {'wiki/log.md', 'wiki/hot.md'} | set(_LEDGERS) | anexadas | catalogos_ok
    for path, write in writes.items():
        if write.get('mode') == 'replace' and path not in permitidos_replace and path not in selected:
            motivos.append(f'{path}: reemplazo fuera de la lista blanca de la política')
    conocidos = set(_COUPLED) | set(catalogs) | set(_LEDGERS) | set(candidates)
    for path in writes:
        if path.startswith('.raw/') or path in conocidos or path == 'wiki/overview.md' or path.startswith('wiki/meta/'):
            continue
        motivos.append(f'{path}: escritura fuera de wiki/ y {prefijo} no permitida por la política')

    plan = report.get('plan')
    changed = plan.get('changed_paths') if isinstance(plan, dict) else None
    if not isinstance(changed, list):
        motivos.append('el informe no contiene plan.changed_paths')
    else:
        extra = sorted(p for p in changed if p not in writes and p not in _ENGINE_MANAGED)
        if extra:
            motivos.append('el plan cambia rutas no declaradas: ' + ', '.join(map(str, extra)))
    return {'permitido': not motivos, 'motivos': motivos}


def leer_anteriores(vault: Path | str, frozen_bundle: Mapping[str, Any]) -> Dict[str, Optional[bytes]]:
    """Lee sin seguir enlaces el contenido actual de cada ruta de ``wiki/`` reemplazada."""
    from .transaction import MAX_TRANSACTION_FILE_BYTES, read_vault_regular

    resultado: Dict[str, Optional[bytes]] = {}
    for write in frozen_bundle.get('writes', []):
        if not isinstance(write, dict) or write.get('mode') != 'replace':
            continue
        path = write.get('path')
        if isinstance(path, str) and path.startswith('wiki/') and (path.endswith('.md') or path in _LEDGERS):
            resultado[path] = read_vault_regular(Path(vault), path, limit=MAX_TRANSACTION_FILE_BYTES)
    return resultado


def comprobar_origenes(vault: Path | str, bundle: Mapping[str, Any], directorio: Path | str) -> None:
    """Limita de dónde lee ``content_file`` un paquete aprobado por la política de autoingesta.

    La CLI lee ``content_file`` con sus propios permisos, no con los del agente:
    sin este límite, un paquete podría copiar en la bóveda cualquier archivo
    legible (por ejemplo, la transcripción de otra sesión) aunque las reglas
    ``Read`` del agente lo prohíban. Solo se admite, ya resuelto (sin ``..``
    ni enlaces), un archivo dentro del directorio del paquete (el directorio de
    trabajo del agente) o dentro de ``procesando/`` de la autoingesta (la
    conversación normalizada). Las rutas de Windows se traducen antes (WSL).
    """
    from .autoingesta import PROCESANDO, directorio_autoingesta
    from .paths import canonical, is_relative_to
    from .rutas_windows import ruta_desde_windows

    raiz_paquete = Path(os.path.realpath(directorio))
    permitidos = [raiz_paquete]
    try:
        base = directorio_autoingesta(canonical(vault), crear=False)
    except Exception:
        base = None
    if base is not None:
        permitidos.append(Path(os.path.realpath(base / PROCESANDO)))
    writes = bundle.get('writes')
    for indice, write in enumerate(writes if isinstance(writes, list) else []):
        if not isinstance(write, dict) or 'content_file' not in write:
            continue
        valor = write['content_file']
        if not isinstance(valor, str) or not valor or '\x00' in valor:
            continue  # la validación del motor lo rechaza con su propio código
        origen = Path(ruta_desde_windows(valor))
        if not origen.is_absolute():
            origen = raiz_paquete / origen
        real = Path(os.path.realpath(origen))
        if not any(real == permitido or is_relative_to(real, permitido) for permitido in permitidos):
            raise TransactionValidationError(
                'CONTENT_FILE_NOT_ALLOWED',
                f'write {indice}: content_file must be inside the bundle directory or the autoingest spool: {valor}',
            )


def _politica_de_la_boveda(vault: Path | str, policy_path: Path | str) -> Path:
    """Exige que la política sea ``<vault>/.vault-meta/autoingesta/politica.json`` y que la autoingesta esté habilitada."""
    from .autoingesta import ARCHIVO_POLITICA, AutoingestaError, cargar_config, directorio_autoingesta
    from .paths import canonical
    from .rutas_windows import ruta_desde_windows

    try:
        base = directorio_autoingesta(vault, crear=False)
        config = cargar_config(vault) if base is not None else None
    except AutoingestaError as exc:
        raise TransactionValidationError('AUTOINGESTA_DISABLED', f'la configuración de autoingesta no es válida: {exc}') from exc
    if base is None or config is None or config.get('enabled') is not True:
        raise TransactionValidationError('AUTOINGESTA_DISABLED', 'la autoingesta no está habilitada en esta bóveda')
    esperada = base / ARCHIVO_POLITICA
    # En WSL, una ruta de Windows (C:/Users/...) se compara por su forma de Linux.
    candidata = Path(ruta_desde_windows(str(policy_path)))
    if canonical(candidata.parent) / candidata.name != esperada:
        raise TransactionValidationError(
            'POLICY_PATH_NOT_ALLOWED',
            'solo se acepta la política de la bóveda: .vault-meta/autoingesta/politica.json')
    return esperada


def _elemento_de(vault: Path | str, frozen_bundle: Mapping[str, Any], *, repeticion: bool) -> Optional[Dict[str, Any]]:
    """Metadatos del elemento en ``procesando/`` (o en ``hecho/`` al repetir) que nombra el operation_id."""
    from .autoingesta import (
        HECHO, PROCESANDO, AutoingestaError, directorio_autoingesta, leer_metadatos,
    )

    operation_id = frozen_bundle.get('operation_id')
    coincidencia = OPERACION_AUTOINGESTA.match(operation_id) if isinstance(operation_id, str) else None
    if coincidencia is None:
        return None
    base = directorio_autoingesta(vault, crear=False)
    if base is None:
        return None
    for estado in (PROCESANDO, HECHO) if repeticion else (PROCESANDO,):
        try:
            return leer_metadatos(base, estado, coincidencia.group(1))
        except (AutoingestaError, OSError, ValueError):
            continue
    return None


def decision_politica(vault: Path | str, policy_path: Path | str, frozen_bundle: Mapping[str, Any],
                      report: Mapping[str, Any], *, comprobar_anexado: bool = True) -> Dict[str, Any]:
    """Carga la política de la bóveda, lee el contenido anterior y evalúa; añade el sha de la política.

    Solo se acepta ``<vault>/.vault-meta/autoingesta/politica.json`` con la
    autoingesta habilitada, y el paquete debe corresponder a un elemento del
    ejecutor (``autoingesta-<id>``) presente en ``procesando/``.
    """
    ruta = _politica_de_la_boveda(vault, policy_path)
    politica, sha = cargar_politica(ruta)
    anteriores = leer_anteriores(vault, frozen_bundle) if comprobar_anexado else {}
    elemento = _elemento_de(vault, frozen_bundle, repeticion=not comprobar_anexado)
    decision = evaluar_politica(politica, sha, frozen_bundle, report,
                                anteriores=anteriores, comprobar_anexado=comprobar_anexado,
                                elemento=elemento)
    decision['policy_sha256'] = sha
    return decision
