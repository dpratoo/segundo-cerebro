#!/usr/bin/env python3
"""Arma el paquete de la autoingesta para el claude.exe falso de la prueba E2E de Windows.

El claude.exe falso (``claude_falso.cs``) lo ejecuta en Git Bash con el
intermediario ``python3``, igual que el agente real ejecuta la CLI: este script
corre dentro de WSL y recibe ya traducida la ruta del prompt. Lee las líneas de
datos del prompt y escribe ``<directorio de trabajo>/paquete.json`` con lo que
produciría el agente:

- la fuente en ``.raw`` (``content_file`` en la misma forma que da el prompt);
- su página en ``wiki/sources/`` y una nota atómica en ``wiki/concepts/``;
- una afirmación provisional con evidencia en la fuente;
- ``wiki/index.md`` y ``wiki/log.md`` ampliados sin quitar nada, y
  ``wiki/hot.md`` reescrito;
- los dos registros de procedencia.

También funciona fuera de WSL, con rutas POSIX en el prompt: así lo usa la prueba
unitaria que comprueba que el paquete sigue pasando la política. No forma parte
del producto.

Uso: ``armar_paquete.py <ruta de prompt.txt>``
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))

from claude_obsidian.rutas_windows import ruta_desde_windows  # noqa: E402

# Igual que workflow._HEADER.
FRONTMATTER = re.compile(r"\A---\r?\n.*?\r?\n---(?:\r?\n|$)", re.S)


class ErrorPaquete(Exception):
    pass


def dato(prompt: str, nombre: str) -> str:
    coincidencia = re.search(r"^- " + re.escape(nombre) + r": (.+)$", prompt, re.M)
    if coincidencia is None:
        raise ErrorPaquete(f"el prompt no trae el dato {nombre!r}")
    return coincidencia.group(1).strip()


def separar(texto: str) -> tuple[str, str]:
    coincidencia = FRONTMATTER.match(texto)
    if coincidencia is None:
        return "", texto
    return texto[: coincidencia.end()], texto[coincidencia.end():]


def sha(datos: bytes) -> str:
    return hashlib.sha256(datos).hexdigest()


def enlace(ruta: str, titulo: str) -> str:
    return f"[[{ruta[:-3]}|{titulo}]]"


def ampliar_indice(previo: str, nuevas: dict[str, str]) -> str:
    """Inserta cada línea nueva al principio de su sección (o al final)."""

    lineas = previo.splitlines(keepends=True)
    if lineas and not lineas[-1].endswith("\n"):
        lineas[-1] += "\n"
    for encabezado, linea in nuevas.items():
        posicion = next((i for i, actual in enumerate(lineas) if actual.rstrip("\r\n") == encabezado), None)
        if posicion is None:
            lineas.extend(["\n", encabezado + "\n", "\n", linea + "\n"])
            continue
        destino = posicion + 1
        if destino < len(lineas) and not lineas[destino].strip():
            destino += 1
        lineas.insert(destino, linea + "\n")
    return "".join(lineas)


def ampliar_bitacora(previo: str, entrada: str) -> str:
    """Pone la entrada nueva después del preámbulo y antes de la historia."""

    frontmatter, cuerpo = separar(previo)
    lineas = cuerpo.splitlines(keepends=True)
    inicio = next((i for i, linea in enumerate(lineas) if linea.startswith("## ")), len(lineas))
    preambulo = "".join(lineas[:inicio]).rstrip("\n")
    historia = "".join(lineas[inicio:])
    texto = frontmatter + (preambulo + "\n\n" if preambulo else "\n") + entrada
    if historia:
        texto += "\n" + historia
    return texto


def armar(prompt: str) -> tuple[Path, dict]:
    vault = Path(ruta_desde_windows(dato(prompt, "Bóveda")))
    fuente_prompt = dato(prompt, "Fuente")
    fuente = Path(ruta_desde_windows(fuente_prompt))
    sha_fuente = dato(prompt, "SHA-256 de la fuente")
    operation_id = dato(prompt, "operation_id")
    destino = dato(prompt, "Destino de la fuente")
    source_id = dato(prompt, "source_id")
    approval_basis = json.loads(dato(prompt, "approval_basis"))
    trabajo = Path(ruta_desde_windows(dato(prompt, "Directorio de trabajo")))
    for ruta in (vault, trabajo):
        if not ruta.is_dir():
            raise ErrorPaquete(f"no existe la carpeta {ruta}")
    datos_fuente = fuente.read_bytes()
    if sha(datos_fuente) != sha_fuente:
        raise ErrorPaquete("el SHA-256 de la fuente no coincide con el del prompt")
    texto_fuente = datos_fuente.decode("utf-8")

    hoy = time.strftime("%Y-%m-%d", time.gmtime())
    ahora = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    corto = operation_id.split("-")[1][:8]
    ruta_fuente = f"wiki/sources/conversacion-e2e-{corto}.md"
    ruta_nota = f"wiki/concepts/decision-e2e-{corto}.md"
    titulo_fuente = f"Conversación de la prueba E2E de Windows ({corto})"
    titulo_nota = f"Decisión: validar la autoingesta en Windows ({corto})"
    afirmacion = f"clm-e2e-{corto}"
    turno = re.search(r"^## (Usuario(?: · \d\d:\d\d)?)\s*$", texto_fuente, re.M)
    localizador = turno.group(1) if turno else "Usuario"

    escrituras: list[dict] = []
    esperados: dict[str, str | None] = {}

    def escribir(ruta: str, contenido: str) -> None:
        actual = vault / ruta
        if actual.is_file():
            escrituras.append({"path": ruta, "mode": "replace", "content": contenido})
            esperados[ruta] = sha(actual.read_bytes())
        else:
            escrituras.append({"path": ruta, "mode": "create", "content": contenido})
            esperados[ruta] = None

    def leer(ruta: str) -> str | None:
        actual = vault / ruta
        return actual.read_text(encoding="utf-8") if actual.is_file() else None

    # La fuente: el motor lee content_file (en la forma del prompt) y comprueba el hash.
    escrituras.append({"path": destino, "mode": "create", "content_file": fuente_prompt, "sha256": sha_fuente})
    esperados[destino] = None

    escribir(
        ruta_fuente,
        "---\n"
        "type: source\n"
        f'title: "{titulo_fuente}"\n'
        f"created: {hoy}\n"
        f"updated: {hoy}\n"
        "status: seed\n"
        "tags:\n"
        "  - source\n"
        "  - conversation\n"
        "source_type: conversation\n"
        f"source_id: {source_id}\n"
        f"sha256: {sha_fuente}\n"
        "authority: primary\n"
        "review_state: unreviewed\n"
        "---\n\n"
        f"# {titulo_fuente}\n\n"
        f"Conversación de Claude Code guardada por la autoingesta en `{destino}`.\n\n"
        f"Nota derivada: {enlace(ruta_nota, titulo_nota)}.\n",
    )
    escribir(
        ruta_nota,
        "---\n"
        "type: concept\n"
        f'title: "{titulo_nota}"\n'
        f"created: {hoy}\n"
        f"updated: {hoy}\n"
        "status: seed\n"
        "tags:\n"
        "  - concept\n"
        "  - decision\n"
        "sources:\n"
        f'  - "[[{ruta_fuente[:-3]}]]"\n'
        "claim_ids:\n"
        f"  - {afirmacion}\n"
        "---\n\n"
        f"# {titulo_nota}\n\n"
        "En la conversación se decidió validar la autoingesta de punta a punta en Windows, "
        "con GitHub Actions y WSL en lugar de una máquina virtual.\n\n"
        f"Fuente: {enlace(ruta_fuente, titulo_fuente)}.\n",
    )

    nuevas = {
        "## Fuentes": "- " + enlace(ruta_fuente, titulo_fuente),
        "## Conceptos": "- " + enlace(ruta_nota, titulo_nota),
    }
    indice = leer("wiki/index.md")
    escribir("wiki/index.md", ampliar_indice(indice if indice is not None else "# Índice\n", nuevas))

    entrada = (
        f"## [{hoy}] ingest | {operation_id}\n\n"
        f"Autoingesta de la prueba E2E de Windows (conversación `{corto}`).\n\n"
        f"- Fuente: {enlace(ruta_fuente, titulo_fuente)}\n"
        f"- Nota: {enlace(ruta_nota, titulo_nota)}\n"
    )
    bitacora = leer("wiki/log.md")
    escribir("wiki/log.md", ampliar_bitacora(bitacora, entrada) if bitacora is not None else "# Bitácora\n\n" + entrada)

    frontmatter_hot = separar(leer("wiki/hot.md") or "")[0]
    escribir(
        "wiki/hot.md",
        frontmatter_hot
        + ("\n" if frontmatter_hot else "")
        + "# Contexto reciente\n\n"
        "## Última actualización\n\n"
        f"{hoy}: autoingesta `{operation_id}` (prueba E2E de Windows): "
        f"{enlace(ruta_fuente, titulo_fuente)} y {enlace(ruta_nota, titulo_nota)}.\n",
    )

    for nombre, campo in (("source", "sources"), ("claim", "claims")):
        ruta = f"wiki/meta/ledgers/{nombre}-ledger.json"
        previo = leer(ruta)
        registro = json.loads(previo) if previo is not None else {"schema": f"claude-obsidian.{nombre}-ledger.v1", campo: {}}
        registro["generated_at"] = ahora
        if nombre == "source":
            registro[campo][source_id] = {
                "origin": {"kind": "file", "locator": destino},
                "title": titulo_fuente,
                "content_kind": "conversation",
                "authority": "primary",
                "review_status": "unreviewed",
                "content_sha256": sha_fuente,
                "ingested_at": hoy,
                "retrieved_at": None,
                "refresh_due": None,
                "independence_key": None,
                "supersedes": None,
                "pages": sorted([ruta_fuente, ruta_nota]),
            }
        else:
            registro[campo][afirmacion] = {
                "text": "La autoingesta de Windows se valida de punta a punta con GitHub Actions y WSL.",
                "risk": "normal",
                "assessment": "provisional",
                "confidence": "low",
                "location": {"path": ruta_nota, "anchor": None},
                "reviewed_at": None,
                "notes": "Afirmación de la prueba E2E de Windows.",
                "supersedes": None,
                "evidence": [{"source_id": source_id, "relation": "supports", "locator": localizador}],
            }
        escribir(ruta, json.dumps(registro, ensure_ascii=False, indent=2) + "\n")

    paquete = {
        "schema": "claude-obsidian.transaction.v1",
        "operation_id": operation_id,
        "operation_type": "ingest",
        "approval_basis": approval_basis,
        "expected_hashes": esperados,
        "writes": escrituras,
    }
    return trabajo / "paquete.json", paquete


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("uso: armar_paquete.py <ruta de prompt.txt>", file=sys.stderr)
        return 2
    try:
        destino, paquete = armar(Path(argv[1]).read_text(encoding="utf-8"))
    except (ErrorPaquete, OSError, ValueError) as exc:
        print(f"armar_paquete: {exc}", file=sys.stderr)
        return 1
    destino.write_text(json.dumps(paquete, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"armar_paquete: {len(paquete['writes'])} escrituras para {paquete['operation_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
