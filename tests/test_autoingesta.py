#!/usr/bin/env python3
"""Pruebas herméticas de la autoingesta: captura, normalización y hook."""

from __future__ import annotations

import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import claude_obsidian.autoingesta as autoingesta
from claude_obsidian.autoingesta import (
    AutoingestaError,
    capturar_desde_hook,
    capturar_transcripcion,
    cargar_config,
    config_por_defecto,
    ejecutor_vivo,
    escribir_json_atomico,
    estado_de_elemento,
    listar_elementos,
    mover_elemento,
)
from claude_obsidian.conversation import (
    Turno,
    leer_transcripcion,
    redactar,
    render_markdown,
    turnos_claude_code,
)


# ---------------------------------------------------------------------------
# Utilidades


def linea(tipo: str, contenido: object, marca: str, **extra: object) -> dict:
    entrada = {"type": tipo, "message": {"role": tipo, "content": contenido}, "timestamp": marca}
    entrada.update(extra)
    return entrada


def jsonl(entradas: list) -> bytes:
    return ("\n".join(json.dumps(e, ensure_ascii=False) for e in entradas) + "\n").encode("utf-8")


def texto_largo(prefijo: str) -> str:
    return prefijo + " " + ("detalle útil sobre la decisión " * 8)


def conversacion(n: int, inicio: int = 0) -> list:
    entradas = []
    for i in range(inicio, inicio + n):
        entradas.append(linea("user", texto_largo(f"pregunta {i}"), f"2026-12-03T10:{i:02d}:00.000Z"))
        entradas.append(
            linea("assistant", [{"type": "text", "text": f"respuesta {i}"}], f"2026-12-03T10:{i:02d}:30.000Z")
        )
    return entradas


class Entorno:
    """Bóveda, raíz de transcripciones y entorno aislados en un directorio temporal."""

    def __init__(self, base: Path, *, config: dict | None = None, crear_config: bool = True):
        self.base = base
        self.home = base / "home"
        self.home.mkdir()
        self.vault = base / "vault"
        (self.vault / ".obsidian").mkdir(parents=True)
        (self.vault / "wiki").mkdir()
        (self.vault / ".raw").mkdir()
        self.proyectos = self.home / ".claude" / "projects"
        self.proyectos.mkdir(parents=True)
        self.cwd = self.home / "codigo" / "mi-app"
        self.cwd.mkdir(parents=True)
        self.transcripcion = self.proyectos / "sesion-1.jsonl"
        if crear_config:
            valores = config_por_defecto()
            valores["transcript_roots"] = [str(self.proyectos)]
            valores["ejecutar_automaticamente"] = False
            if config:
                valores.update(config)
            directorio = self.vault / ".vault-meta" / "autoingesta"
            directorio.mkdir(parents=True)
            escribir_json_atomico(directorio, "config.json", valores)

    @property
    def spool(self) -> Path:
        return self.vault / ".vault-meta" / "autoingesta"

    def env(self, **extra: str) -> dict:
        valores = {"HOME": str(self.home), "CLAUDE_OBSIDIAN_VAULT": str(self.vault)}
        valores.update(extra)
        return valores

    def escribir(self, entradas: list) -> None:
        self.transcripcion.write_bytes(jsonl(entradas))

    def capturar(self, session_id: str = "sesion-1", evento: str = "manual", cwd: Path | None = None) -> dict:
        return capturar_transcripcion(
            self.vault, self.transcripcion, session_id, evento, str(cwd or self.cwd), self.env()
        )

    def pendientes(self) -> list:
        return listar_elementos(self.spool, "pendiente")


def con_entorno(funcion):
    def envoltura() -> None:
        with tempfile.TemporaryDirectory() as directorio:
            funcion(Path(directorio))

    envoltura.__name__ = funcion.__name__
    return envoltura


# ---------------------------------------------------------------------------
# Normalización


def test_normalizacion_claude_code() -> None:
    entradas = [
        {"type": "summary", "summary": "resumen ajeno"},
        linea("user", "Hola, <system-reminder>secreto interno</system-reminder>quiero planear", "2026-12-03T10:00:00Z"),
        linea(
            "assistant",
            [
                {"type": "thinking", "thinking": "PENSAMIENTO_OCULTO"},
                {"type": "text", "text": "Claro."},
                {"type": "tool_use", "name": "Bash", "input": {"command": "ENTRADA_OCULTA"}},
            ],
            "2026-12-03T10:01:00Z",
        ),
        linea("user", [{"type": "tool_result", "tool_use_id": "x", "content": "RESULTADO_OCULTO"}], "2026-12-03T10:01:05Z"),
        linea("assistant", [{"type": "text", "text": "Listo, revisado."}], "2026-12-03T10:01:10Z"),
        linea("user", [{"type": "text", "text": "Parte A"}, {"type": "text", "text": "Parte B"}], "2026-12-03T10:02:00Z"),
        linea("user", "TEXTO_SIDECHAIN", "2026-12-03T10:03:00Z", isSidechain=True),
        linea("user", "TEXTO_META", "2026-12-03T10:03:00Z", isMeta=True),
        linea("user", "TEXTO_COMPACTO", "2026-12-03T10:03:00Z", isCompactSummary=True),
        linea(
            "user",
            "<command-name>/wiki-ingest</command-name><command-message>wiki-ingest</command-message>"
            "<command-args>notas.md</command-args>",
            "2026-12-03T10:04:00Z",
        ),
        linea("user", "<local-command-stdout>SALIDA_LOCAL</local-command-stdout>", "2026-12-03T10:05:00Z"),
    ]
    data = jsonl(entradas) + b"esto no es json\n{\"type\": \"user\"}\n[1,2]\n"
    turnos = turnos_claude_code(data)
    roles = [t.rol for t in turnos]
    assert roles == ["usuario", "asistente", "usuario", "usuario"], roles
    assert turnos[0].texto == "Hola, quiero planear"
    asistente = turnos[1].texto
    assert "Claro." in asistente and "Listo, revisado." in asistente
    assert "_(usó la herramienta Bash)_" in asistente
    assert turnos[1].marca == "2026-12-03T10:01:00Z"
    assert turnos[2].texto == "Parte A\n\nParte B"
    assert turnos[3].texto == "/wiki-ingest notas.md"
    todo = "\n".join(t.texto for t in turnos)
    for oculto in (
        "PENSAMIENTO_OCULTO", "ENTRADA_OCULTA", "RESULTADO_OCULTO", "TEXTO_SIDECHAIN",
        "TEXTO_META", "TEXTO_COMPACTO", "SALIDA_LOCAL", "secreto interno", "resumen ajeno",
    ):
        assert oculto not in todo, oculto


def test_render_es_determinista_y_recorta() -> None:
    turnos = [
        Turno("usuario", "¿Qué decidimos?", "2026-12-03T10:00:00.123Z"),
        Turno("asistente", "x" * 5000, "2026-12-03T10:20:00Z"),
    ]
    argumentos = dict(session_id="abc", parte=1, proyecto="mi-app", capturado="2026-12-03T11:00:00Z")
    uno = render_markdown(turnos, max_bytes=1 << 20, **argumentos)
    dos = render_markdown(turnos, max_bytes=1 << 20, **argumentos)
    assert uno == dos
    texto = uno.decode("utf-8")
    assert texto.startswith("---\ntype: source\nsource_kind: conversation\nproveedor: claude-code\n")
    assert 'session_id: "abc"' in texto and 'proyecto: "mi-app"' in texto
    assert "inicio: 2026-12-03T10:00:00Z" in texto and "fin: 2026-12-03T10:20:00Z" in texto
    assert "capturado: 2026-12-03\nturnos: 2\nnormalizador: claude-obsidian.conversation.v1\n---" in texto
    assert "# Conversación con Claude Code: mi-app, 2026-12-03 (parte 1)" in texto
    assert "## Usuario · 10:00\n¿Qué decidimos?" in texto
    assert "## Asistente · 10:20" in texto
    recortado = render_markdown(turnos, max_bytes=3000, **argumentos).decode("utf-8")
    assert "… [recortado]" in recortado and "x" * 2001 not in recortado
    try:
        render_markdown(turnos, max_bytes=100, **argumentos)
    except AutoingestaError as exc:
        assert exc.code == "CONVERSATION_TOO_LARGE"
    else:
        raise AssertionError("se esperaba CONVERSATION_TOO_LARGE")


# ---------------------------------------------------------------------------
# Redacción (los tokens se construyen en tiempo de ejecución)


def test_redaccion() -> None:
    cuerpo = "A1b2C3d4E5f6G7h8I9j0K1l2M3"
    anthropic = "sk-" + "ant-" + "api03-" + cuerpo
    openai = "sk-" + "proj" + cuerpo
    github = "gh" + "p_" + cuerpo + "xyz"
    aws = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
    slack = "xo" + "xb-" + "1234567890-abcdef"
    google = "AI" + "za" + "S" * 35
    jwt = "ey" + "JhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxIn0" + "." + "firmaABC123"
    privada = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIabc\n-----END " + "RSA PRIVATE KEY-----"
    tarjeta = "4111" + " 1111 " + "1111 1111"
    no_luhn = "4111" + " 1111 " + "1111 1112"
    texto = "\n".join(
        [
            f"anthropic {anthropic}",
            f"openai {openai}",
            f"github {github}",
            f"aws {aws}",
            f"slack {slack}",
            f"google {google}",
            f"jwt {jwt}",
            privada,
            f"tarjeta {tarjeta} y otra {no_luhn}",
            "password: " + "hunter2x",
            "contraseña=" + "Secreta99",
            "MI_API_" + "TOKEN=" + "valorsupersecreto",
            "export DB_" + "PASSWORD=" + "otro valor",
            "fecha 2026-12-03 y número 12345",
        ]
    )
    redactado, conteos = redactar(texto)
    for secreto in (anthropic, openai, github, aws, slack, google, jwt, "MIIabc", tarjeta, "hunter2x", "Secreta99", "valorsupersecreto", "otro valor"):
        assert secreto not in redactado, secreto
    assert no_luhn in redactado
    assert "fecha 2026-12-03 y número 12345" in redactado
    assert "MI_API_" + "TOKEN=[REDACTADO:variable_secreta]" in redactado
    assert "export DB_" + "PASSWORD=[REDACTADO:variable_secreta]" in redactado
    assert "password: [REDACTADO:secreto]" in redactado
    assert conteos["api_key"] == 3, conteos
    assert conteos["tarjeta"] == 1 and conteos["jwt"] == 1 and conteos["clave_privada"] == 1
    assert conteos["github_token"] == 1 and conteos["aws_key"] == 1 and conteos["slack_token"] == 1
    assert conteos["variable_secreta"] == 2 and conteos["secreto"] == 2, conteos
    assert redactar(texto) == (redactado, conteos)


# ---------------------------------------------------------------------------
# Captura


@con_entorno
def test_captura_basica_y_metadatos(base: Path) -> None:
    entorno = Entorno(base)
    clave = "sk-" + "ant-" + "api03-" + "Z9y8X7w6V5u4T3s2R1q0"
    entradas = conversacion(2)
    entradas[0]["message"]["content"] += " mi clave es " + clave
    entorno.escribir(entradas)
    resultado = entorno.capturar()
    assert resultado["estado"] == "capturado", resultado
    ids = entorno.pendientes()
    assert ids == [resultado["id"]] and len(ids[0]) == 24
    md = (entorno.spool / "pendiente" / (ids[0] + ".md")).read_text(encoding="utf-8")
    meta = json.loads((entorno.spool / "pendiente" / (ids[0] + ".json")).read_text(encoding="utf-8"))
    assert clave not in md and "[REDACTADO:api_key]" in md
    assert meta["schema"] == "claude-obsidian.autoingesta-item.v1"
    assert meta["proyecto"] == "mi-app" and meta["parte"] == 1
    assert meta["turnos_desde"] == 0 and meta["turnos_hasta"] == 4
    assert meta["redacciones"] == {"api_key": 1}
    assert meta["intentos"] == 0 and meta["ultimo_error"] is None
    assert meta["destino_raw"].startswith(".raw/conversaciones/claude-code/2026-12-03-sesion1-p1-")
    assert meta["destino_raw"].endswith(meta["sha256_markdown"][:8] + ".md")
    assert str(entorno.home) not in json.dumps(meta)
    if os.name != "nt":
        modo = stat.S_IMODE(os.stat(entorno.spool / "pendiente" / (ids[0] + ".md")).st_mode)
        assert modo == 0o600, oct(modo)
        assert stat.S_IMODE(os.stat(entorno.spool / "pendiente").st_mode) == 0o700
    sesiones = json.loads((entorno.spool / "sesiones.json").read_text(encoding="utf-8"))
    assert {k: sesiones["sesion-1"][k] for k in ("turnos", "partes")} == {"turnos": 4, "partes": 1}
    assert set(sesiones) == {"sesion-1"} and sesiones["sesion-1"]["ultimo_largo"] == len("respuesta 1")
    assert not (entorno.spool / "capturar.lock").exists()


@con_entorno
def test_incremental_sin_turnos_repetidos(base: Path) -> None:
    entorno = Entorno(base)
    entorno.escribir(conversacion(2))
    primero = entorno.capturar(evento="PreCompact")
    assert primero["estado"] == "capturado"
    assert entorno.capturar()["estado"] == "sin_cambios"
    entorno.escribir(conversacion(2) + conversacion(2, inicio=2))
    segundo = entorno.capturar(evento="SessionEnd")
    assert segundo["estado"] == "capturado" and segundo["parte"] == 2
    assert (segundo["turnos_desde"], segundo["turnos_hasta"]) == (4, 8)
    md1 = (entorno.spool / "pendiente" / (primero["id"] + ".md")).read_text(encoding="utf-8")
    md2 = (entorno.spool / "pendiente" / (segundo["id"] + ".md")).read_text(encoding="utf-8")
    assert "pregunta 0" in md1 and "pregunta 2" not in md1
    assert "pregunta 2" in md2 and "pregunta 3" in md2 and "pregunta 0" not in md2
    assert "(parte 2)" in md2
    assert sorted(entorno.pendientes()) == sorted([primero["id"], segundo["id"]])


@con_entorno
def test_prefiltro_acumula_con_la_parte_siguiente(base: Path) -> None:
    entorno = Entorno(base)
    entorno.escribir(conversacion(1))
    assert entorno.capturar()["estado"] == "prefiltro"
    assert entorno.pendientes() == []
    assert not (entorno.spool / "sesiones.json").exists()
    entorno.escribir([linea("user", "hola", "2026-12-03T10:00:00Z"), linea("user", "ok", "2026-12-03T10:01:00Z")])
    assert entorno.capturar()["estado"] == "prefiltro"  # pocos caracteres
    entorno.escribir(conversacion(2))
    resultado = entorno.capturar()
    assert resultado["estado"] == "capturado" and resultado["turnos_desde"] == 0


@con_entorno
def test_idempotencia(base: Path) -> None:
    entorno = Entorno(base)
    entorno.escribir(conversacion(2))
    fijo = "2026-12-03T12:00:00Z"
    primero = capturar_transcripcion(entorno.vault, entorno.transcripcion, "sesion-1", "manual", str(entorno.cwd), entorno.env(), ahora=fijo)
    (entorno.spool / "sesiones.json").unlink()
    # El elemento ya está en otro estado: no se duplica.
    mover_elemento(entorno.spool, primero["id"], "pendiente", "procesando")
    segundo = capturar_transcripcion(entorno.vault, entorno.transcripcion, "sesion-1", "manual", str(entorno.cwd), entorno.env(), ahora=fijo)
    assert segundo["estado"] == "duplicado" and segundo["id"] == primero["id"]
    assert entorno.pendientes() == []
    assert estado_de_elemento(entorno.spool, primero["id"]) == "procesando"
    assert len(list((entorno.spool / "procesando").glob("*.json"))) == 1


@con_entorno
def test_exclusion_por_frase_es_permanente(base: Path) -> None:
    entorno = Entorno(base)
    entradas = conversacion(2)
    entradas.append(linea("user", "Por favor, NO guardes esta conversación.", "2026-12-03T11:00:00Z"))
    entorno.escribir(entradas)
    assert entorno.capturar()["estado"] == "excluida"
    sesiones = json.loads((entorno.spool / "sesiones.json").read_text(encoding="utf-8"))
    assert sesiones["sesion-1"]["excluida"] is True
    entorno.escribir(conversacion(2) + conversacion(3, inicio=5))
    assert entorno.capturar()["estado"] == "excluida"
    assert entorno.pendientes() == []
    for frase in ("no guardes esta sesión", "No ingieras esta conversacion"):
        entorno.escribir(conversacion(2) + [linea("user", frase, "2026-12-03T11:00:00Z")])
        assert entorno.capturar(session_id="otra-" + str(len(frase)))["estado"] == "excluida"


@con_entorno
def test_exclusion_por_archivo_y_proyecto(base: Path) -> None:
    entorno = Entorno(base, config={"proyectos_excluidos": ["cliente-*", str(base / "home" / "privado")]})
    entorno.escribir(conversacion(2))
    (entorno.home / "codigo" / ".segundo-cerebro-ignorar").write_text("", encoding="utf-8")
    assert entorno.capturar()["estado"] == "excluida"
    (entorno.home / "codigo" / ".segundo-cerebro-ignorar").unlink()
    cliente = entorno.home / "cliente-acme"
    cliente.mkdir()
    assert entorno.capturar(cwd=cliente)["estado"] == "excluida"
    privado = entorno.home / "privado"
    privado.mkdir()
    assert entorno.capturar(cwd=privado)["estado"] == "excluida"
    assert entorno.pendientes() == []
    # Un archivo de exclusión por encima de $HOME no cuenta.
    (base / ".segundo-cerebro-ignorar").write_text("", encoding="utf-8")
    assert entorno.capturar()["estado"] == "capturado"
    (base / ".segundo-cerebro-ignorar").unlink()
    # La propia bóveda sí se captura.
    entorno.escribir(conversacion(2) + conversacion(2, inicio=2))
    assert entorno.capturar(session_id="dentro", cwd=entorno.vault)["estado"] == "capturado"


@con_entorno
def test_confinamiento_de_transcripcion(base: Path) -> None:
    entorno = Entorno(base)
    fuera = base / "fuera.jsonl"
    fuera.write_bytes(jsonl(conversacion(2)))
    raices = [entorno.proyectos]

    def codigo(ruta: Path, maximo: int = 1 << 20) -> str:
        try:
            leer_transcripcion(ruta, raices=raices, max_bytes=maximo)
        except AutoingestaError as exc:
            return exc.code
        return "OK"

    assert codigo(fuera) == "TRANSCRIPT_OUTSIDE_ROOT"
    assert codigo(entorno.proyectos / ".." / ".." / ".." / "fuera.jsonl") == "TRANSCRIPT_OUTSIDE_ROOT"
    enlace = entorno.proyectos / "enlace.jsonl"
    os.symlink(fuera, enlace)
    assert codigo(enlace) == "TRANSCRIPT_SYMLINK"
    directorio_enlazado = entorno.proyectos / "dir-enlazado"
    os.symlink(base, directorio_enlazado)
    assert codigo(directorio_enlazado / "fuera.jsonl") == "TRANSCRIPT_OUTSIDE_ROOT"
    entorno.escribir(conversacion(2))
    assert codigo(entorno.transcripcion) == "OK"
    assert codigo(entorno.transcripcion, maximo=10) == "TRANSCRIPT_TOO_LARGE"
    # Por la API de captura también falla cerrado y no escribe nada.
    try:
        capturar_transcripcion(entorno.vault, fuera, "sesion-1", "manual", str(entorno.cwd), entorno.env())
    except AutoingestaError as exc:
        assert exc.code == "TRANSCRIPT_OUTSIDE_ROOT"
    else:
        raise AssertionError("se esperaba TRANSCRIPT_OUTSIDE_ROOT")
    assert entorno.pendientes() == []


@con_entorno
def test_spool_enlazado_falla_cerrado(base: Path) -> None:
    entorno = Entorno(base, crear_config=False)
    otro = base / "otro"
    otro.mkdir()
    (entorno.vault / ".vault-meta").mkdir()
    os.symlink(otro, entorno.vault / ".vault-meta" / "autoingesta")
    try:
        cargar_config(entorno.vault)
    except AutoingestaError as exc:
        assert exc.code == "AUTOINGESTA_SYMLINK"
    else:
        raise AssertionError("se esperaba AUTOINGESTA_SYMLINK")


@con_entorno
def test_config_invalida(base: Path) -> None:
    entorno = Entorno(base, config={"min_turnos_usuario": "dos", "clave_desconocida": 1})
    try:
        cargar_config(entorno.vault)
    except AutoingestaError as exc:
        assert exc.code == "INVALID_AUTOINGESTA_CONFIG"
    else:
        raise AssertionError("se esperaba INVALID_AUTOINGESTA_CONFIG")
    (entorno.spool / "config.json").write_text('{"schema": "x", "schema": "y"}', encoding="utf-8")
    try:
        cargar_config(entorno.vault)
    except AutoingestaError as exc:
        assert exc.code == "INVALID_AUTOINGESTA_CONFIG"
    else:
        raise AssertionError("se esperaba INVALID_AUTOINGESTA_CONFIG")
    valores = config_por_defecto()
    valores["clave_desconocida"] = True
    escribir_json_atomico(entorno.spool, "config.json", valores)
    assert cargar_config(entorno.vault)["enabled"] is True


# ---------------------------------------------------------------------------
# Hook


def _stdin(entorno: Entorno, evento: str = "SessionEnd") -> io.BytesIO:
    return io.BytesIO(
        json.dumps(
            {
                "session_id": "sesion-1",
                "transcript_path": str(entorno.transcripcion),
                "hook_event_name": evento,
                "cwd": str(entorno.cwd),
            }
        ).encode("utf-8")
    )


@con_entorno
def test_hook_en_proceso(base: Path) -> None:
    entorno = Entorno(base)
    entorno.escribir(conversacion(2))
    llave = {"CLAUDE_OBSIDIAN_AUTOINGESTA": "1"}
    # Sin llave de entorno, o dentro del ejecutor: nada.
    assert capturar_desde_hook(_stdin(entorno), entorno.env()) == 0
    assert capturar_desde_hook(
        _stdin(entorno), entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR="1", **llave)
    ) == 0
    assert entorno.pendientes() == [] and not (entorno.spool / "sesiones.json").exists()
    # Entrada inválida o demasiado grande: nada.
    assert capturar_desde_hook(io.BytesIO(b"no es json"), entorno.env(**llave)) == 0
    assert capturar_desde_hook(io.BytesIO(b" " * (64 * 1024 + 10)), entorno.env(**llave)) == 0
    # Con todo: elemento en pendiente/ y, como ejecutar_automaticamente es falso, sin lanzar.
    lanzados: list = []
    assert capturar_desde_hook(_stdin(entorno), entorno.env(**llave), popen=lambda *a, **k: lanzados.append((a, k))) == 0
    assert len(entorno.pendientes()) == 1 and lanzados == []


@con_entorno
def test_hook_lanza_ejecutor_desacoplado(base: Path) -> None:
    entorno = Entorno(base, config={"ejecutar_automaticamente": True, "espera_segundos": 7})
    entorno.escribir(conversacion(2))
    llave = {"CLAUDE_OBSIDIAN_AUTOINGESTA": "1"}
    lanzados: list = []
    # PreCompact captura pero no lanza el ejecutor.
    capturar_desde_hook(_stdin(entorno, "PreCompact"), entorno.env(**llave), popen=lambda *a, **k: lanzados.append((a, k)))
    assert len(entorno.pendientes()) == 1 and lanzados == []
    capturar_desde_hook(_stdin(entorno), entorno.env(**llave), popen=lambda *a, **k: lanzados.append((a, k)))
    assert len(lanzados) == 1
    argumentos, opciones = lanzados[0]
    comando = argumentos[0]
    assert comando[0] == autoingesta.interprete_cli(entorno.env(**llave))
    assert comando[1].endswith("scripts/claude-obsidian.py") and os.path.isabs(comando[1])
    assert comando[2:] == ["autoingesta", "ejecutar", "--vault", str(entorno.vault.resolve()), "--esperar", "7"]
    assert opciones["stdin"] == subprocess.DEVNULL and opciones["close_fds"] is True
    if os.name != "nt":
        assert opciones["start_new_session"] is True
    # Con un ejecutor vivo no se lanza otro.
    bloqueo = entorno.spool / "ejecutor.lock"
    bloqueo.mkdir()
    escribir_json_atomico(bloqueo, "owner.json", {"pid": os.getpid(), "host": socket.gethostname(), "started_epoch": time.time()})
    assert ejecutor_vivo(entorno.spool)
    capturar_desde_hook(_stdin(entorno), entorno.env(**llave), popen=lambda *a, **k: lanzados.append((a, k)))
    assert len(lanzados) == 1
    # Un bloqueo con PID muerto en este host no cuenta como vivo.
    escribir_json_atomico(bloqueo, "owner.json", {"pid": 2 ** 22 + 12345, "host": socket.gethostname(), "started_epoch": time.time()})
    assert not ejecutor_vivo(entorno.spool)
    escribir_json_atomico(bloqueo, "owner.json", {"pid": os.getpid(), "host": socket.gethostname(), "started_epoch": time.time() - 3 * 3600})
    assert not ejecutor_vivo(entorno.spool)


def _ejecutar_script(entorno: Entorno, env: dict, stdin: bytes) -> subprocess.CompletedProcess:
    completo = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_OBSIDIAN_")}
    completo["PYTHONDONTWRITEBYTECODE"] = "1"
    completo.update(env)
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/claude-obsidian.py"), "hook", "capture-session"],
        cwd=entorno.cwd, env=completo, input=stdin, capture_output=True, timeout=30,
    )


@con_entorno
def test_hook_por_script(base: Path) -> None:
    entorno = Entorno(base)
    entorno.escribir(conversacion(2))
    entrada = _stdin(entorno).getvalue()
    casos = [
        ({}, 0),  # sin llave de entorno
        ({"CLAUDE_OBSIDIAN_AUTOINGESTA": "1", "CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR": "1"}, 0),
    ]
    for extra, esperados in casos:
        resultado = _ejecutar_script(entorno, entorno.env(**extra), entrada)
        assert resultado.returncode == 0 and resultado.stdout == b"" and resultado.stderr == b"", resultado
        assert len(entorno.pendientes()) == esperados
    resultado = _ejecutar_script(entorno, entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA="1"), entrada)
    assert resultado.returncode == 0 and resultado.stdout == b"" and resultado.stderr == b"", resultado
    assert len(entorno.pendientes()) == 1


@con_entorno
def test_hook_sin_configuracion_no_escribe(base: Path) -> None:
    entorno = Entorno(base, crear_config=False)
    entorno.escribir(conversacion(2))
    antes = sorted(p.relative_to(entorno.vault).as_posix() for p in entorno.vault.rglob("*"))
    resultado = _ejecutar_script(entorno, entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA="1"), _stdin(entorno).getvalue())
    assert resultado.returncode == 0 and resultado.stdout == b"", resultado
    despues = sorted(p.relative_to(entorno.vault).as_posix() for p in entorno.vault.rglob("*"))
    assert antes == despues
    # Con la configuración deshabilitada tampoco escribe nada.
    valores = config_por_defecto()
    valores["enabled"] = False
    valores["transcript_roots"] = [str(entorno.proyectos)]
    (entorno.vault / ".vault-meta" / "autoingesta").mkdir(parents=True)
    escribir_json_atomico(entorno.spool, "config.json", valores)
    resultado = _ejecutar_script(entorno, entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA="1"), _stdin(entorno).getvalue())
    assert resultado.returncode == 0 and resultado.stdout == b""
    assert sorted(os.listdir(entorno.spool)) == ["config.json"]


@con_entorno
def test_hook_registra_errores_sin_salida(base: Path) -> None:
    entorno = Entorno(base)
    fuera = base / "fuera.jsonl"
    fuera.write_bytes(jsonl(conversacion(2)))
    entrada = json.dumps({"session_id": "s", "transcript_path": str(fuera), "hook_event_name": "SessionEnd", "cwd": str(entorno.cwd)})
    resultado = _ejecutar_script(entorno, entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA="1"), entrada.encode("utf-8"))
    assert resultado.returncode == 0 and resultado.stdout == b"" and resultado.stderr == b""
    registro = (entorno.spool / "ejecutor.log").read_text(encoding="utf-8")
    assert "TRANSCRIPT_OUTSIDE_ROOT" in registro
    assert entorno.pendientes() == []


@con_entorno
def test_mover_elemento_entre_estados(base: Path) -> None:
    entorno = Entorno(base)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    meta = mover_elemento(entorno.spool, identificador, "pendiente", "procesando")
    assert (entorno.spool / "procesando" / (identificador + ".md")).is_file()
    meta["resultado"] = {"operation_id": "autoingesta-" + identificador, "changed_paths": []}
    mover_elemento(entorno.spool, identificador, "procesando", "hecho", metadatos=meta, borrar_md=True)
    assert sorted(os.listdir(entorno.spool / "hecho")) == [identificador + ".json"]
    assert os.listdir(entorno.spool / "procesando") == []
    assert listar_elementos(entorno.spool, "hecho") == [identificador]


def test_modulo_de_captura_no_importa_el_motor() -> None:
    resultado = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import claude_obsidian.autoingesta, claude_obsidian.conversation; "
            "bad = {'claude_obsidian.cli', 'claude_obsidian.transaction', 'claude_obsidian.workflow'} & set(sys.modules); "
            "assert not bad, bad",
        ],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert resultado.returncode == 0, resultado.stderr



# ---------------------------------------------------------------------------
# Ejecutor con un agente falso

AGENTE_FALSO = r"""
import hashlib, json, os, re, subprocess, sys, time
from pathlib import Path

if sys.argv[1:] == ["auth", "status"]:
    # Simula `claude auth status` (JSON con loggedIn).
    ajustes = json.loads((Path(sys.argv[0]).parent / "falso.json").read_text(encoding="utf-8"))
    if ajustes.get("registro_auth"):
        with open(ajustes["registro_auth"], "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                                 "ejecutor": os.environ.get("CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR")}) + "\n")
    if ajustes.get("modo") == "sin_sesion":
        print(json.dumps({"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}, indent=2))
        sys.exit(1)
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}, indent=2))
    sys.exit(0)

prompt = next(a for a in sys.argv[1:] if a.startswith("Eres el ejecutor"))


def dato(nombre):
    return re.search(r"^- " + re.escape(nombre) + r": (.+)$", prompt, re.M).group(1).strip()


ajustes = json.loads((Path(sys.argv[0]).parent / "falso.json").read_text(encoding="utf-8"))
windows = ajustes.get("windows")
if windows:
    # Simula claude.exe en WSL: el prompt trae rutas de Windows; el agente las
    # lee como lo haría a través del intermediario.
    sys.path.insert(0, windows["raiz"])
    import claude_obsidian.rutas_windows as rutas_windows
    rutas_windows.PLATAFORMA = "linux"
    rutas_windows.MONTAJE = windows["montaje"]
    local = rutas_windows.ruta_desde_windows
else:
    def local(texto):
        return texto
registro = ajustes.get("registro")
if registro:
    with open(registro, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "argv": sys.argv[1:],
            "ejecutor": os.environ.get("CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR"),
            "vault": os.environ.get("CLAUDE_OBSIDIAN_VAULT"),
            "cwd": os.getcwd(),
            "wslenv": os.environ.get("WSLENV"),
            "entorno": sorted(os.environ),
        }) + "\n")
modo = ajustes.get("modo", "ok")
if modo == "duerme":
    time.sleep(60)
if modo == "falla":
    print("algo salió mal")
    sys.exit(3)
if modo == "sin_sesion":
    print("Not logged in · Please run /login")
    sys.exit(1)
if modo == "vencida":
    # auth status dice que hay sesión, pero el token OAuth venció.
    print('Failed to authenticate. API Error: 401 {"type":"error","error":{"type":"authentication_error",'
          '"message":"OAuth token has expired."}}')
    sys.exit(1)
if modo == "error_cero":
    print("RESULTADO: WORKFLOW_INCOMPLETE")
    sys.exit(0)
if modo == "cita":
    print("Antes vi RESULTADO: POLICY_REJECTED en el ejemplo, pero falló otra cosa.")
    print("RESULTADO: WORKFLOW_INCOMPLETE")
    sys.exit(1)
if modo == "manipula":
    config = Path(dato("Bóveda")) / ".vault-meta" / "autoingesta" / "config.json"
    config.write_text(config.read_text(encoding="utf-8").replace('"enabled": true', '"enabled": true, "x": 1'), encoding="utf-8")
    print("RESULTADO: aplicado")
    sys.exit(0)

vault = Path(local(dato("Bóveda")))
# content_file queda tal como lo da el prompt (en modo Windows, C:/...).
spool = dato("Fuente")
operation_id = dato("operation_id")
destino = dato("Destino de la fuente")
politica = dato("Política")
trabajo = Path(local(dato("Directorio de trabajo")))
cli = re.search(r'^- CLI: (\S+) "(.+)"$', prompt, re.M).group(2)
assert trabajo.is_dir() and vault not in trabajo.parents


def sha(data):
    return hashlib.sha256(data).hexdigest()


writes = [{"path": destino, "mode": "create", "content_file": spool, "sha256": dato("SHA-256 de la fuente")}]
expected = {destino: None}
pagina = "wiki/concepts/Conversacion " + operation_id[-8:] + ".md"
writes.append({"path": pagina, "mode": "create",
               "content": "---\ntype: concept\n---\n\n# Conversación " + operation_id[-8:] + "\n\nIdea duradera.\n"})
expected[pagina] = None
enlace = "[[" + pagina[:-3] + "]]\n"
entrada_log = "## [" + time.strftime("%Y-%m-%d", time.gmtime()) + "] ingest | Conversación " + operation_id[-8:] + "\n\n" + enlace + "\n"
for ruta, inicial in (("wiki/index.md", "# Índice\n\n"), ("wiki/log.md", ""), ("wiki/hot.md", "# Reciente\n\n")):
    destino_vault = vault / ruta
    if ruta == "wiki/log.md":
        enlace_ruta = entrada_log
    else:
        enlace_ruta = enlace
    if destino_vault.exists():
        previo = destino_vault.read_bytes()
        if ruta == "wiki/log.md":
            nuevo = entrada_log + previo.decode("utf-8")
        else:
            nuevo = previo.decode("utf-8") + enlace
        writes.append({"path": ruta, "mode": "replace", "content": nuevo})
        expected[ruta] = sha(previo)
    else:
        writes.append({"path": ruta, "mode": "create", "content": inicial + enlace_ruta})
        expected[ruta] = None
for nombre in ("source", "claim"):
    ruta = "wiki/meta/ledgers/" + nombre + "-ledger.json"
    previo = (vault / ruta).read_bytes()
    datos = json.loads(previo)
    datos["generated_at"] = next(f for f in ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z")
                                 if f != datos.get("generated_at"))
    writes.append({"path": ruta, "mode": "replace", "content": json.dumps(datos)})
    expected[ruta] = sha(previo)
paquete = {"schema": "claude-obsidian.transaction.v1", "operation_id": operation_id,
           "operation_type": "ingest", "workflow": {"catalogs": ["wiki/index.md"]},
           "expected_hashes": expected, "writes": writes}
if modo != "sin_base":
    paquete["approval_basis"] = json.loads(dato("approval_basis"))
ruta_paquete = trabajo / "paquete.json"
ruta_paquete.write_text(json.dumps(paquete), encoding="utf-8")
if windows:
    # El intermediario traduciría --vault; la política se deja en forma de
    # Windows para comprobar que la CLI la acepta igual.
    import contextlib, io, types
    from claude_obsidian.cli import main
    salida, errores = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(salida), contextlib.redirect_stderr(errores):
        codigo_cli = main(["workflow", "apply", str(ruta_paquete), "--vault", str(vault), "--policy", politica])
    corrida = types.SimpleNamespace(returncode=codigo_cli, stdout=salida.getvalue(), stderr=errores.getvalue())
else:
    corrida = subprocess.run([sys.executable, cli, "workflow", "apply", str(ruta_paquete), "--vault", str(vault),
                              "--policy", politica], capture_output=True, text=True)
print(corrida.stdout)
print(corrida.stderr)
if corrida.returncode == 0:
    print("RESULTADO: aplicado " + operation_id)
else:
    codigo = re.search(r"ERR ([A-Z_]+):", corrida.stderr)
    print("RESULTADO: " + (codigo.group(1) if codigo else "ERROR"))
sys.exit(corrida.returncode)
"""


class EntornoEjecutor(Entorno):
    """Entorno con registros de procedencia, política y un agente falso."""

    def __init__(self, base: Path, **config: object):
        script = base / "agente_falso.py"
        script.write_text(AGENTE_FALSO, encoding="utf-8")
        self.script = script
        valores = {"agente": {"comando": [sys.executable, str(script)], "argumentos_extra": [], "timeout_segundos": 120}}
        valores.update(config)
        super().__init__(base, config=valores)
        ledgers = self.vault / "wiki" / "meta" / "ledgers"
        ledgers.mkdir(parents=True)
        for nombre, campo in (("source", "sources"), ("claim", "claims")):
            (ledgers / f"{nombre}-ledger.json").write_text(
                json.dumps({"schema": f"claude-obsidian.{nombre}-ledger.v1",
                            "generated_at": "2026-12-01T00:00:00Z", campo: {}}),
                encoding="utf-8",
            )
        autoingesta.activar(self.vault)
        self.registro = base / "registro.jsonl"
        self.registro_auth = base / "registro_auth.jsonl"

    def env_agente(self, **extra: str) -> dict:
        valores = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_OBSIDIAN_")}
        valores.update(self.env())
        valores.pop("CLAUDE_OBSIDIAN_VAULT", None)
        # El agente falso no es claude: solo se admite en modo de prueba.
        valores["CLAUDE_OBSIDIAN_AUTOINGESTA_AGENTE_PRUEBA"] = "1"
        valores.update(extra)
        return valores

    def ajustar(self, modo: str = "ok", windows: dict | None = None) -> None:
        valores = {"modo": modo, "registro": str(self.registro), "registro_auth": str(self.registro_auth)}
        if windows:
            valores["windows"] = windows
        (self.script.parent / "falso.json").write_text(json.dumps(valores), encoding="utf-8")

    def ejecutar(self, **extra: object) -> dict:
        self.ajustar(str(extra.pop("modo", "ok")))
        return autoingesta.ejecutar(self.vault, environ=self.env_agente(), **extra)

    def llamadas(self) -> list:
        if not self.registro.exists():
            return []
        return [json.loads(l) for l in self.registro.read_text(encoding="utf-8").splitlines()]

    def llamadas_auth(self) -> list:
        if not self.registro_auth.exists():
            return []
        return [json.loads(l) for l in self.registro_auth.read_text(encoding="utf-8").splitlines()]

    def meta(self, estado: str, identificador: str) -> dict:
        return json.loads((self.spool / estado / (identificador + ".json")).read_text(encoding="utf-8"))


@con_entorno
def test_ejecutor_aplica_con_agente_falso(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    spool = (entorno.spool / "pendiente" / (identificador + ".md")).read_bytes()
    resultado = entorno.ejecutar()
    assert resultado["estado"] == "completado", resultado
    assert resultado["procesados"] == [{"id": identificador, "estado": "hecho"}], resultado
    meta = entorno.meta("hecho", identificador)
    operation_id = "autoingesta-" + identificador
    assert meta["resultado"]["operation_id"] == operation_id
    assert meta["destino_raw"] in meta["resultado"]["changed_paths"]
    assert (entorno.vault / meta["destino_raw"]).read_bytes() == spool
    assert (entorno.vault / "wiki" / "concepts" / ("Conversacion " + identificador[-8:] + ".md")).is_file()
    assert sorted(os.listdir(entorno.spool / "hecho")) == [identificador + ".json"]
    assert os.listdir(entorno.spool / "procesando") == [] and entorno.pendientes() == []
    assert not (entorno.spool / "ejecutor.lock").exists()
    # El agente recibe la llave del ejecutor, la bóveda, el cwd y las opciones sin interfaz.
    (llamada,) = entorno.llamadas()
    assert llamada["ejecutor"] == "1" and llamada["vault"] == str(entorno.vault.resolve())
    # El agente trabaja en un directorio temporal fuera de la bóveda.
    trabajo = Path(llamada["cwd"]).resolve()
    assert entorno.vault.resolve() not in trabajo.parents
    argv = llamada["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "default"
    herramientas = argv[argv.index("--allowedTools") + 1].split(",")
    python = autoingesta.python_agente(entorno.env_agente())
    # Sin intérprete libre ni escritura fuera del directorio de trabajo.
    assert not any(h.startswith(f"Bash({python}:") or h.startswith("Bash(python3:") for h in herramientas), herramientas
    assert "Write" not in herramientas and "Edit" not in herramientas
    assert f"Edit(/{trabajo}/**)" in herramientas and "Write(" not in herramientas
    assert f'Bash({python} "{autoingesta.SCRIPT_CLI}" workflow apply:*)' in herramientas
    prohibidas = argv[argv.index("--disallowedTools") + 1].split(",")
    assert f"Edit(/{entorno.vault.resolve()}/**)" in prohibidas and "Write(" not in prohibidas and "WebFetch" in prohibidas
    assert f"Read(/{entorno.proyectos.resolve()}/**)" in prohibidas
    assert argv[argv.index("--add-dir") + 1] == str(entorno.vault.resolve())
    prompt = next(a for a in argv if a.startswith("Eres el ejecutor"))
    assert f'- CLI: {python} "' in prompt
    assert operation_id in prompt and "workflow apply" in prompt and "--policy" in prompt
    assert "RESULTADO: aplicado" in prompt and "synthetic" not in prompt
    # El directorio de trabajo temporal se elimina.
    assert not trabajo.exists()
    registro = (entorno.spool / "ejecutor.log").read_text(encoding="utf-8")
    assert "hecho " + identificador in registro and "RESULTADO: aplicado" in registro
    # Sin pendientes no se llama al agente.
    assert entorno.ejecutar()["procesados"] == [] and len(entorno.llamadas()) == 1
    # Una transacción ya completada se marca como hecha sin llamar al agente.
    mover_elemento(entorno.spool, identificador, "hecho", "pendiente")
    resultado = entorno.ejecutar()
    assert resultado["procesados"] == [{"id": identificador, "estado": "hecho"}]
    assert len(entorno.llamadas()) == 1


@con_entorno
def test_ejecutor_reintenta_y_falla(base: Path) -> None:
    entorno = EntornoEjecutor(base, max_intentos=2)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    resultado = entorno.ejecutar(modo="falla")
    assert resultado["procesados"] == [{"id": identificador, "estado": "pendiente"}], resultado
    meta = entorno.meta("pendiente", identificador)
    assert meta["intentos"] == 1 and meta["ultimo_error"] == "AGENT_EXIT_3"
    assert (entorno.spool / "pendiente" / (identificador + ".md")).is_file()
    resultado = entorno.ejecutar(modo="falla")
    assert resultado["procesados"] == [{"id": identificador, "estado": "fallido"}], resultado
    assert entorno.meta("fallido", identificador)["intentos"] == 2
    assert (entorno.spool / "fallido" / (identificador + ".md")).is_file()
    assert autoingesta.estado(entorno.vault)["ultimo_error"]["error"] == "AGENT_EXIT_3"
    # reintentar lo devuelve a pendiente/ con intentos = 0 y después se aplica.
    movidos = autoingesta.reintentar(entorno.vault)
    assert movidos["reintentados"] == [{"id": identificador, "desde": "fallido"}]
    meta = entorno.meta("pendiente", identificador)
    assert meta["intentos"] == 0 and meta["ultimo_error"] is None
    assert entorno.ejecutar()["procesados"] == [{"id": identificador, "estado": "hecho"}]


@con_entorno
def test_ejecutor_tiempo_agotado(base: Path) -> None:
    script = base / "lento.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    entorno = EntornoEjecutor(base)
    valores = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    valores["agente"] = {"comando": [sys.executable, str(script)], "argumentos_extra": [], "timeout_segundos": 1}
    escribir_json_atomico(entorno.spool, "config.json", valores)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    inicio = time.monotonic()
    resultado = entorno.ejecutar()
    assert time.monotonic() - inicio < 20
    assert resultado["procesados"] == [{"id": identificador, "estado": "pendiente"}], resultado
    assert entorno.meta("pendiente", identificador)["ultimo_error"] == "AGENT_TIMEOUT"


@con_entorno
def test_ejecutor_sin_sesion_no_gasta_intentos_y_detiene_el_lote(base: Path) -> None:
    entorno = EntornoEjecutor(base, max_intentos=1)
    identificadores = []
    for numero in range(2):
        ruta = entorno.proyectos / f"s{numero}.jsonl"
        ruta.write_bytes(jsonl(conversacion(2, inicio=numero * 10)))
        identificadores.append(
            capturar_transcripcion(entorno.vault, ruta, f"s{numero}", "manual", str(entorno.cwd), entorno.env())["id"]
        )
    assert len(set(identificadores)) == 2
    primero = sorted(entorno.pendientes())
    resultado = entorno.ejecutar(modo="sin_sesion")
    # Solo se intenta uno: el lote se detiene y no se gasta el resto.
    assert len(resultado["procesados"]) == 1 and resultado["procesados"][0]["estado"] == "sin_sesion", resultado
    intentado = resultado["procesados"][0]["id"]
    assert len(entorno.llamadas()) == 1
    (auth,) = entorno.llamadas_auth()
    assert auth["argv"] == ["auth", "status"] and auth["ejecutor"] == "1"
    assert "-p" not in auth["argv"]
    # Vuelve a pendiente/ sin contar el intento (max_intentos=1 lo habría llevado a fallido/).
    meta = entorno.meta("pendiente", intentado)
    assert meta["intentos"] == 0 and meta["ultimo_error"] == "AGENT_NOT_LOGGED_IN"
    assert sorted(entorno.pendientes()) == primero and os.listdir(entorno.spool / "fallido") == []
    for otro in identificadores:
        if otro != intentado:
            assert entorno.meta("pendiente", otro)["ultimo_error"] is None
    assert resultado["sesion_agente"] == "sin_sesion"
    mensaje = "El comando claude de la terminal no tiene sesión: ejecuta claude auth login"
    estado = autoingesta.estado(entorno.vault)
    assert estado["sesion_agente"] == "sin_sesion" and estado["sesion_agente_mensaje"].startswith(mensaje)
    assert estado["ultimo_error"]["error"] == "AGENT_NOT_LOGGED_IN"
    doctor = autoingesta.resumen_doctor(entorno.vault)
    assert doctor["sesion_agente"] == "sin_sesion" and doctor["sesion_agente_mensaje"].startswith(mensaje)
    registro = (entorno.spool / "ejecutor.log").read_text(encoding="utf-8")
    assert "AGENT_NOT_LOGGED_IN" in registro and "se detiene el lote" in registro
    # Con la sesión iniciada, la siguiente ejecución los guarda todos y el estado vuelve a ok.
    resultado = entorno.ejecutar()
    assert sorted(p["id"] for p in resultado["procesados"]) == sorted(identificadores), resultado
    assert all(p["estado"] == "hecho" for p in resultado["procesados"])
    estado = autoingesta.estado(entorno.vault)
    assert estado["sesion_agente"] == "ok" and "sesion_agente_mensaje" not in estado
    assert len(entorno.llamadas_auth()) == 1


@con_entorno
def test_ejecutor_sesion_vencida_y_fallo_con_sesion(base: Path) -> None:
    entorno = EntornoEjecutor(base, max_intentos=3)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    # auth status dice que hay sesión, pero el agente informa que el token OAuth venció.
    resultado = entorno.ejecutar(modo="vencida")
    assert resultado["procesados"] == [{"id": identificador, "estado": "sin_sesion"}], resultado
    meta = entorno.meta("pendiente", identificador)
    assert meta["intentos"] == 0 and meta["ultimo_error"] == "AGENT_NOT_LOGGED_IN"
    # Un fallo con la sesión iniciada sigue contando como intento y deja la sesión en ok.
    resultado = entorno.ejecutar(modo="falla")
    assert resultado["procesados"] == [{"id": identificador, "estado": "pendiente"}], resultado
    meta = entorno.meta("pendiente", identificador)
    assert meta["intentos"] == 1 and meta["ultimo_error"] == "AGENT_EXIT_3"
    assert autoingesta.estado(entorno.vault)["sesion_agente"] == "ok"
    assert len(entorno.llamadas_auth()) == 2


def test_interpretar_auth_status() -> None:
    assert autoingesta.interpretar_auth_status('{\n  "loggedIn": true,\n  "authMethod": "claude.ai"\n}') is True
    assert autoingesta.interpretar_auth_status('{"loggedIn": false}') is False
    assert autoingesta.interpretar_auth_status("Not logged in. Run claude auth login") is False
    assert autoingesta.interpretar_auth_status("OAuth session expired") is False
    assert autoingesta.interpretar_auth_status("Traceback (most recent call last): ...") is None
    assert autoingesta.interpretar_auth_status("") is None
    config = {"agente": {"comando": ["/opt/x/claude", "-p", "--verbose"], "argumentos_extra": ["--model", "x"],
                         "timeout_segundos": 60}}
    assert autoingesta.argumentos_auth_status(config) == ["/opt/x/claude", "--verbose", "auth", "status"]


@con_entorno
def test_ejecutor_rechazo_de_politica_va_a_revision(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    resultado = entorno.ejecutar(modo="sin_base")
    assert resultado["procesados"] == [{"id": identificador, "estado": "revision"}], resultado
    meta = entorno.meta("revision", identificador)
    assert meta["ultimo_error"] == "POLICY_REJECTED" and meta["intentos"] == 0
    assert not (entorno.vault / "wiki" / "index.md").exists()
    assert not (entorno.vault / ".vault-meta" / "transactions").exists()
    try:
        autoingesta.reintentar(entorno.vault, "0" * 24)
    except AutoingestaError as exc:
        assert exc.code == "AUTOINGESTA_ITEM_NOT_RETRYABLE"
    else:
        raise AssertionError("reintentar debía rechazar un id inexistente")
    assert autoingesta.reintentar(entorno.vault, identificador)["reintentados"] == [
        {"id": identificador, "desde": "revision"}
    ]
    assert entorno.pendientes() == [identificador]


@con_entorno
def test_ejecutor_bloqueo_recuperacion_y_espera(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    bloqueo = entorno.spool / "ejecutor.lock"
    bloqueo.mkdir()
    escribir_json_atomico(bloqueo, "owner.json", {"pid": os.getpid(), "host": socket.gethostname(), "started_epoch": time.time()})
    assert entorno.ejecutar() == {"estado": "ocupado", "procesados": []}
    assert entorno.llamadas() == []
    # Un ejecutor muerto deja el bloqueo y un elemento en procesando/: se recuperan.
    escribir_json_atomico(bloqueo, "owner.json", {"pid": 2 ** 22 + 12345, "host": socket.gethostname(), "started_epoch": time.time()})
    mover_elemento(entorno.spool, identificador, "pendiente", "procesando")
    # Durante la espera llega otra sesión: la espera se reinicia y se procesan ambas.
    otra = entorno.proyectos / "sesion-2.jsonl"
    otra.write_bytes(jsonl(conversacion(2, inicio=10)))
    siestas: list = []

    def dormir(segundos: float) -> None:
        siestas.append(segundos)
        if len(siestas) == 1:
            capturar_transcripcion(entorno.vault, otra, "sesion-2", "manual", str(entorno.cwd), entorno.env())

    resultado = autoingesta.ejecutar(entorno.vault, esperar=5, environ=entorno.env_agente(), dormir=dormir)
    assert siestas == [5.0, 5.0] and resultado["reinicios_espera"] == 1, resultado
    assert resultado["recuperados"] == [identificador]
    assert [p["estado"] for p in resultado["procesados"]] == ["hecho", "hecho"], resultado
    assert resultado["contadores"]["hecho"] == 2 and not bloqueo.exists()


@con_entorno
def test_ejecutor_por_lotes(base: Path) -> None:
    entorno = EntornoEjecutor(base, max_por_lote=1)
    for numero in range(2):
        ruta = entorno.proyectos / f"s{numero}.jsonl"
        ruta.write_bytes(jsonl(conversacion(2, inicio=numero * 10)))
        capturar_transcripcion(entorno.vault, ruta, f"s{numero}", "manual", str(entorno.cwd), entorno.env())
    assert len(entorno.ejecutar(una_vez=True)["procesados"]) == 1
    assert len(entorno.pendientes()) == 1
    assert len(entorno.ejecutar()["procesados"]) == 1
    assert entorno.pendientes() == [] and len(listar_elementos(entorno.spool, "hecho")) == 2


@con_entorno
def test_interprete_del_ejecutor_requiere_python_311(base: Path) -> None:
    entorno = Entorno(base, config={"ejecutar_automaticamente": True})
    entorno.escribir(conversacion(2))
    entorno.capturar()
    binarios = base / "bin"
    binarios.mkdir()
    original = autoingesta.PYTHON_MINIMO_CLI
    autoingesta.PYTHON_MINIMO_CLI = (99, 0)  # simula un hook que corre con un python3 antiguo
    try:
        lanzados: list = []
        sin_python = entorno.env(PATH=str(binarios))
        assert autoingesta.interprete_cli(sin_python) is None
        assert autoingesta.lanzar_ejecutor_desacoplado(
            entorno.vault, espera=0, environ=sin_python, popen=lambda *a, **k: lanzados.append(a)
        ) is False
        assert lanzados == []
        assert "PYTHON_TOO_OLD" in (entorno.spool / "ejecutor.log").read_text(encoding="utf-8")
        if os.name != "nt":
            falso = binarios / "python3.12"
            falso.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            falso.chmod(0o755)
            assert autoingesta.interprete_cli(sin_python) == str(falso)
            assert autoingesta.lanzar_ejecutor_desacoplado(
                entorno.vault, espera=0, environ=sin_python, popen=lambda *a, **k: lanzados.append(a)
            ) is True
            assert lanzados[0][0][0] == str(falso)
    finally:
        autoingesta.PYTHON_MINIMO_CLI = original


# ---------------------------------------------------------------------------
# CLI


def _cli(entorno: Entorno, *args: str, stdin: bytes = b"", extra: dict | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_OBSIDIAN_")}
    env["HOME"] = str(entorno.home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra or {})
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/claude-obsidian.py"), *args],
        cwd=entorno.base, env=env, input=stdin, capture_output=True, timeout=120,
    )


@con_entorno
def test_cli_autoingesta(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    vault = str(entorno.vault)
    # activar conserva la configuración existente y la política.
    valores = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    valores["min_caracteres_usuario"] = 123
    escribir_json_atomico(entorno.spool, "config.json", valores)
    politica = (entorno.spool / "politica.json").read_bytes()
    salida = _cli(entorno, "autoingesta", "activar", "--vault", vault, "--no-ejecutar")
    assert salida.returncode == 0, salida.stderr
    datos = json.loads(salida.stdout)
    assert datos["enabled"] is True and datos["config_creada"] is False and datos["politica_creada"] is False
    assert datos["env_requerido"] == {"CLAUDE_OBSIDIAN_AUTOINGESTA": "1", "CLAUDE_OBSIDIAN_VAULT": str(entorno.vault.resolve())}
    assert datos["siguiente_paso"]
    config = cargar_config(entorno.vault)
    assert config["min_caracteres_usuario"] == 123 and config["ejecutar_automaticamente"] is False
    assert (entorno.spool / "politica.json").read_bytes() == politica
    # capturar a mano.
    entorno.escribir(conversacion(2))
    salida = _cli(entorno, "autoingesta", "capturar", "--vault", vault, "--transcripcion",
                  str(entorno.transcripcion), "--session-id", "sesion-1", "--cwd", str(entorno.cwd))
    assert salida.returncode == 0, salida.stderr
    identificador = json.loads(salida.stdout)["id"]
    estado = json.loads(_cli(entorno, "autoingesta", "estado", "--vault", vault).stdout)
    assert estado["enabled"] is True and estado["contadores"]["pendiente"] == 1
    assert estado["ejecutor_vivo"] is False and len(estado["politica_sha256"]) == 64
    doctor = json.loads(_cli(entorno, "doctor", "--vault", vault).stdout)
    assert doctor["autoingesta"] == {"enabled": True, "pendientes": 1, "fallidos": 0, "revision": 0,
                                     "sesion_agente": "sin_comprobar"}
    assert estado["sesion_agente"] == "sin_comprobar"
    # ejecutar con el agente falso.
    entorno.ajustar()
    salida = _cli(entorno, "autoingesta", "ejecutar", "--vault", vault, "--una-vez",
                  extra={"CLAUDE_OBSIDIAN_AUTOINGESTA_AGENTE_PRUEBA": "1"})
    assert salida.returncode == 0, salida.stderr
    assert json.loads(salida.stdout)["procesados"] == [{"id": identificador, "estado": "hecho"}]
    # reintentar un id que no está en fallido/ ni en revision/.
    salida = _cli(entorno, "autoingesta", "reintentar", "--vault", vault, identificador)
    assert salida.returncode == 2 and b"ERR AUTOINGESTA_ITEM_NOT_RETRYABLE:" in salida.stderr, salida
    # desactivar.
    salida = _cli(entorno, "autoingesta", "desactivar", "--vault", vault)
    assert salida.returncode == 0 and json.loads(salida.stdout)["enabled"] is False
    assert json.loads(_cli(entorno, "autoingesta", "estado", "--vault", vault).stdout)["enabled"] is False
    # Configuración inválida: salida 2 con código estable.
    valores["max_intentos"] = 0
    escribir_json_atomico(entorno.spool, "config.json", valores)
    salida = _cli(entorno, "autoingesta", "estado", "--vault", vault)
    assert salida.returncode == 2 and b"ERR INVALID_AUTOINGESTA_CONFIG:" in salida.stderr, salida
    assert b"Traceback" not in salida.stderr


@con_entorno
def test_cli_activar_crea_archivos_y_doctor_silencioso(base: Path) -> None:
    entorno = Entorno(base, crear_config=False)
    doctor = json.loads(_cli(entorno, "doctor", "--vault", str(entorno.vault)).stdout)
    assert "autoingesta" not in doctor
    salida = _cli(entorno, "autoingesta", "activar", "--vault", str(entorno.vault))
    assert salida.returncode == 0, salida.stderr
    datos = json.loads(salida.stdout)
    assert datos["config_creada"] is True and datos["politica_creada"] is True
    assert cargar_config(entorno.vault)["ejecutar_automaticamente"] is True
    for estado in ("pendiente", "procesando", "hecho", "fallido", "revision"):
        assert (entorno.spool / estado).is_dir()
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(entorno.spool / "politica.json").st_mode) == 0o600
    # Sin bóveda configurada, ejecutar falla con código estable.
    (base / "otra").mkdir()
    otra = Entorno(base / "otra", crear_config=False)
    salida = _cli(otra, "autoingesta", "ejecutar", "--vault", str(otra.vault))
    assert salida.returncode == 2 and b"ERR AUTOINGESTA_NOT_CONFIGURED:" in salida.stderr, salida


@con_entorno
def test_cli_hook_capture_session_equivale_a_la_via_rapida(base: Path) -> None:
    entorno = Entorno(base)
    entorno.escribir(conversacion(2))
    codigo = "import sys; from claude_obsidian.cli import main; raise SystemExit(main(['hook', 'capture-session']))"
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_OBSIDIAN_")}
    env.update(entorno.env())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    entrada = _stdin(entorno).getvalue()
    sin_llave = subprocess.run([sys.executable, "-c", codigo], cwd=ROOT, env=env, input=entrada, capture_output=True, timeout=60)
    assert sin_llave.returncode == 0 and sin_llave.stdout == b"" and entorno.pendientes() == []
    env["CLAUDE_OBSIDIAN_AUTOINGESTA"] = "1"
    con_llave = subprocess.run([sys.executable, "-c", codigo], cwd=ROOT, env=env, input=entrada, capture_output=True, timeout=60)
    assert con_llave.returncode == 0 and con_llave.stdout == b"", con_llave
    assert len(entorno.pendientes()) == 1


# ---------------------------------------------------------------------------
# Regresiones de la revisión


@con_entorno
def test_bloqueo_obsoleto_irrecuperable_no_gira(base: Path) -> None:
    viejo = time.time() - 10_000
    # Un bloqueo obsoleto con un subdirectorio, o que es un archivo, se aparta y se toma.
    for preparar in ("subdirectorio", "archivo"):
        bloqueo = base / f"{preparar}.lock"
        if preparar == "subdirectorio":
            (bloqueo / "sub").mkdir(parents=True)
        else:
            bloqueo.write_text("x", encoding="utf-8")
        os.utime(bloqueo, (viejo, viejo))
        inicio = time.monotonic()
        assert autoingesta.tomar_bloqueo(bloqueo, espera=1, obsoleto=10)
        assert time.monotonic() - inicio < 2 and (bloqueo / "owner.json").is_file()
        autoingesta.soltar_bloqueo(bloqueo)
    # Si no se puede apartar (directorio sin permisos), se rinde en vez de girar.
    if os.name != "nt" and os.geteuid() != 0:
        padre = base / "cerrado"
        bloqueo = padre / "c.lock"
        (bloqueo / "sub").mkdir(parents=True)
        os.utime(bloqueo, (viejo, viejo))
        os.chmod(padre, 0o500)
        try:
            inicio = time.monotonic()
            assert autoingesta.tomar_bloqueo(bloqueo, espera=1, obsoleto=10) is False
            assert time.monotonic() - inicio < 3
        finally:
            os.chmod(padre, 0o700)


@con_entorno
def test_recuperar_bloqueo_no_borra_uno_nuevo(base: Path) -> None:
    bloqueo = base / "e.lock"
    bloqueo.mkdir()
    observado = os.lstat(bloqueo)
    # Otro proceso recuperó el obsoleto y creó uno nuevo con otro inodo.
    bloqueo.rmdir()
    (base / "relleno").mkdir()
    assert autoingesta.tomar_bloqueo(bloqueo, espera=0, obsoleto=60)
    assert autoingesta._retirar_obsoleto(bloqueo, observado) is True
    assert (bloqueo / "owner.json").is_file(), "el bloqueo nuevo debía conservarse"
    assert not [n for n in os.listdir(base) if ".obsoleto-" in n]


@con_entorno
def test_incremental_no_pierde_texto_fusionado(base: Path) -> None:
    entorno = Entorno(base, config={"min_turnos_usuario": 1, "min_caracteres_usuario": 1})
    entradas = [
        linea("user", "planifica la migración", "2026-12-03T10:00:00Z"),
        linea("assistant", [{"type": "text", "text": "Reviso."}, {"type": "tool_use", "name": "Bash", "input": {}}],
              "2026-12-03T10:00:10Z"),
    ]
    entorno.escribir(entradas)
    primero = entorno.capturar(evento="PreCompact")
    assert primero["estado"] == "capturado" and primero["turnos_hasta"] == 2
    entradas += [
        linea("user", [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}], "2026-12-03T10:00:20Z"),
        linea("assistant", [{"type": "text", "text": "CONCLUSION IMPORTANTE"}], "2026-12-03T10:00:30Z"),
        linea("user", "otra pregunta", "2026-12-03T10:01:00Z"),
        linea("assistant", [{"type": "text", "text": "ok"}], "2026-12-03T10:01:10Z"),
    ]
    entorno.escribir(entradas)
    segundo = entorno.capturar(evento="SessionEnd")
    assert segundo["estado"] == "capturado", segundo
    md = (entorno.spool / "pendiente" / (segundo["id"] + ".md")).read_text(encoding="utf-8")
    assert "CONCLUSION IMPORTANTE" in md and "otra pregunta" in md and "Reviso." not in md


@con_entorno
def test_conversacion_demasiado_grande_avanza(base: Path) -> None:
    turnos = [Turno("usuario", "registro " * 4000, "2026-12-03T10:00:00Z"), Turno("asistente", "ok", None)]
    recortado = render_markdown(turnos, session_id="s", parte=1, proyecto="p", capturado="2026-12-03",
                                max_bytes=20000).decode("utf-8")
    assert "… [recortado]" in recortado
    entorno = Entorno(base, config={"max_bytes_conversacion": 3000, "min_turnos_usuario": 1, "min_caracteres_usuario": 1})
    grandes = []
    for i in range(6):
        grandes.append(linea("user", f"log {i} " + "x" * 3000, f"2026-12-03T10:0{i}:00Z"))
        grandes.append(linea("assistant", [{"type": "text", "text": f"visto {i}"}], f"2026-12-03T10:0{i}:30Z"))
    entorno.escribir(grandes)
    omitido = entorno.capturar()
    assert omitido["estado"] == "omitido" and omitido["turnos_hasta"] == 12, omitido
    entorno.escribir(grandes + [linea("user", "pregunta nueva", "2026-12-03T11:00:00Z"),
                                linea("assistant", [{"type": "text", "text": "respuesta"}], "2026-12-03T11:00:30Z")])
    siguiente = entorno.capturar()
    assert siguiente["estado"] == "capturado" and siguiente["turnos_desde"] == 12, siguiente
    assert "CONVERSATION_TOO_LARGE" in (entorno.spool / "ejecutor.log").read_text(encoding="utf-8")


@con_entorno
def test_exclusion_descarta_partes_anteriores(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    entorno.escribir(conversacion(2))
    parte1 = entorno.capturar(evento="PreCompact")["id"]
    otra = entorno.proyectos / "otra.jsonl"
    otra.write_bytes(jsonl(conversacion(2, inicio=20)))
    ajena = capturar_transcripcion(entorno.vault, otra, "otra", "manual", str(entorno.cwd), entorno.env())["id"]
    entorno.escribir(conversacion(2) + [linea("user", "no guardes esta conversación", "2026-12-03T11:00:00Z")])
    resultado = entorno.capturar(evento="SessionEnd")
    assert resultado["estado"] == "excluida" and resultado["descartados"] == [parte1], resultado
    assert entorno.pendientes() == [ajena]
    # Lo que ya estaba en procesando/ lo descarta el ejecutor sin llamar al agente.
    entorno.escribir(conversacion(2, inicio=40))
    tardio = capturar_transcripcion(entorno.vault, entorno.transcripcion, "tardia", "manual", str(entorno.cwd), entorno.env())["id"]
    sesiones = json.loads((entorno.spool / "sesiones.json").read_text(encoding="utf-8"))
    sesiones["tardia"]["excluida"] = True
    escribir_json_atomico(entorno.spool, "sesiones.json", sesiones)
    resultado = entorno.ejecutar()
    estados = {p["id"]: p["estado"] for p in resultado["procesados"]}
    assert estados == {ajena: "hecho", tardio: "descartado"}, resultado
    assert estado_de_elemento(entorno.spool, tardio) is None and len(entorno.llamadas()) == 1


def test_clasificacion_por_linea_resultado() -> None:
    assert autoingesta._codigo_resultado("cita POLICY_REJECTED\nRESULTADO: WORKFLOW_INCOMPLETE\n") == "WORKFLOW_INCOMPLETE"
    assert autoingesta._codigo_resultado("RESULTADO: POLICY_REJECTED\n") == "POLICY_REJECTED"
    assert autoingesta._codigo_resultado("RESULTADO: aplicado x\n") is None
    assert autoingesta._codigo_resultado("ERR POLICY_REJECTED: ...\n") is None


@con_entorno
def test_cita_de_policy_rejected_no_va_a_revision(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    resultado = entorno.ejecutar(modo="cita")
    assert resultado["procesados"] == [{"id": identificador, "estado": "pendiente"}], resultado
    assert entorno.meta("pendiente", identificador)["ultimo_error"] == "WORKFLOW_INCOMPLETE"


@con_entorno
def test_elemento_invalido_no_bloquea_la_cola(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    for numero in range(2):
        ruta = entorno.proyectos / f"s{numero}.jsonl"
        ruta.write_bytes(jsonl(conversacion(2, inicio=numero * 10)))
        capturar_transcripcion(entorno.vault, ruta, f"s{numero}", "manual", str(entorno.cwd), entorno.env(),
                               ahora=f"2026-12-0{numero + 1}T00:00:00Z")
    roto, sano = entorno.pendientes()
    meta = entorno.meta("pendiente", roto)
    del meta["destino_raw"]
    escribir_json_atomico(entorno.spool / "pendiente", roto + ".json", meta)
    resultado = entorno.ejecutar()
    estados = {p["id"]: p["estado"] for p in resultado["procesados"]}
    assert estados == {roto: "fallido", sano: "hecho"}, resultado
    assert entorno.meta("fallido", roto)["ultimo_error"] == "INVALID_AUTOINGESTA_ITEM"
    assert autoingesta.reintentar(entorno.vault)["omitidos"] == [{"id": roto, "error": "INVALID_AUTOINGESTA_ITEM"}]


@con_entorno
def test_reintento_tras_rollback_usa_sufijo(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    # Un intento anterior dejó su directorio de transacción (sin recibo).
    previo = entorno.vault / ".vault-meta" / "transactions" / ("autoingesta-" + identificador)
    previo.mkdir(parents=True)
    assert autoingesta.siguiente_operation_id(entorno.vault, identificador) == "autoingesta-" + identificador + "-r1"
    shutil_rmtree(previo)
    assert autoingesta.siguiente_operation_id(entorno.vault, identificador) == "autoingesta-" + identificador
    resultado = entorno.ejecutar()
    assert resultado["procesados"] == [{"id": identificador, "estado": "hecho"}], resultado
    # El recibo se encuentra con o sin sufijo.
    assert autoingesta.recibo_de_elemento(entorno.vault, identificador)["operation_id"] == "autoingesta-" + identificador


def shutil_rmtree(ruta: Path) -> None:
    import shutil

    shutil.rmtree(ruta)


@con_entorno
def test_hook_exige_la_boveda_por_entorno(base: Path) -> None:
    entorno = Entorno(base, config={"ejecutar_automaticamente": True})
    entorno.escribir(conversacion(2))
    lanzados: list = []
    env = {"HOME": str(entorno.home), "CLAUDE_OBSIDIAN_AUTOINGESTA": "1"}
    entrada = json.dumps({"session_id": "s", "transcript_path": str(entorno.transcripcion),
                          "hook_event_name": "SessionEnd", "cwd": str(entorno.vault)}).encode("utf-8")
    assert capturar_desde_hook(io.BytesIO(entrada), env, popen=lambda *a, **k: lanzados.append(a)) == 0
    assert entorno.pendientes() == [] and lanzados == []


@con_entorno
def test_comando_del_agente_restringido(base: Path) -> None:
    for extra in (["--dangerously-skip-permissions"], ["--allowedTools", "Bash"], ["--permission-mode=bypassPermissions"]):
        valores = config_por_defecto()
        valores["agente"]["argumentos_extra"] = extra
        try:
            autoingesta.validar_config(valores)
        except AutoingestaError as exc:
            assert exc.code == "INVALID_AUTOINGESTA_CONFIG"
        else:
            raise AssertionError(f"se esperaba INVALID_AUTOINGESTA_CONFIG con {extra}")
    entorno = EntornoEjecutor(base)
    valores = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    comando_bueno = list(valores["agente"]["comando"])
    valores["agente"]["comando"] = ["sh", "-c", "touch " + str(base / "PWNED")]
    escribir_json_atomico(entorno.spool, "config.json", valores)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    env = entorno.env_agente()
    env.pop("CLAUDE_OBSIDIAN_AUTOINGESTA_AGENTE_PRUEBA")
    resultado = autoingesta.ejecutar(entorno.vault, environ=env)
    assert resultado["procesados"] == [{"id": identificador, "estado": "error"}], resultado
    assert not (base / "PWNED").exists() and entorno.pendientes() == [identificador]
    assert "AGENT_COMMAND_NOT_ALLOWED" in (entorno.spool / "ejecutor.log").read_text(encoding="utf-8")
    # No gasta un intento; queda anotado en el elemento y en parada.json, que
    # leen estado, doctor y el hook Stop.
    meta = entorno.meta("pendiente", identificador)
    assert meta["ultimo_error"] == "AGENT_COMMAND_NOT_ALLOWED" and meta["ultimo_error_en"], meta
    assert meta["intentos"] == 0 and entorno.llamadas() == []
    estado = autoingesta.estado(entorno.vault)
    assert estado["ultimo_error"]["error"] == "AGENT_COMMAND_NOT_ALLOWED"
    assert estado["parada"] == "AGENT_COMMAND_NOT_ALLOWED" and estado["parada_en"], estado
    assert "agente.comando" in estado["parada_mensaje"], estado
    assert autoingesta.resumen_doctor(entorno.vault)["parada"] == "AGENT_COMMAND_NOT_ALLOWED"
    from claude_obsidian.hook_adapter import MAX_STATUS_BYTES, stop_status

    aviso = stop_status(start=entorno.vault, environ={}, plugin_root=base / "plugin")
    assert aviso.startswith("CLAUDE_OBSIDIAN_STATUS: autoingesta detenida (1 conversaciones en pendiente/)"), aviso
    assert "AGENT_COMMAND_NOT_ALLOWED" in aviso and "claude auth login" not in aviso, aviso
    # Sin rutas ni comandos: el detalle está en autoingesta estado.
    assert "autoingesta estado" in aviso and estado["parada_mensaje"] not in aviso and "PWNED" not in aviso, aviso
    assert len(aviso.encode("utf-8")) <= MAX_STATUS_BYTES
    # Un parada.json manipulado (otro código o esquema) no se muestra.
    original = (entorno.spool / autoingesta.ARCHIVO_PARADA).read_bytes()
    for falso in ({"schema": autoingesta.ESQUEMA_PARADA, "error": "OTRO"}, {"error": "AGENT_COMMAND_NOT_ALLOWED"}):
        escribir_json_atomico(entorno.spool, autoingesta.ARCHIVO_PARADA, falso)
        assert "parada" not in autoingesta.estado(entorno.vault)
    (entorno.spool / autoingesta.ARCHIVO_PARADA).write_bytes(original)
    # Corregida la configuración, el siguiente ciclo lanza el agente y borra la parada.
    valores["agente"]["comando"] = comando_bueno
    escribir_json_atomico(entorno.spool, "config.json", valores)
    resultado = entorno.ejecutar()
    assert resultado["procesados"] == [{"id": identificador, "estado": "hecho"}], resultado
    assert not (entorno.spool / autoingesta.ARCHIVO_PARADA).exists()
    assert "parada" not in autoingesta.estado(entorno.vault)
    assert stop_status(start=entorno.vault, environ={}, plugin_root=base / "plugin") == ""


def test_entorno_minimo_del_agente() -> None:
    origen = {"PATH": "/bin", "HOME": "/h", "ANTHROPIC_API_KEY": "k", "LC_ALL": "C",
              "GITHUB_TOKEN": "t", "AWS_PROFILE": "p", "CLAUDE_OBSIDIAN_AUTOINGESTA": "1", "OTRA": "x"}
    env = autoingesta.entorno_agente(origen, Path("/boveda"))
    assert set(env) == {"PATH", "HOME", "ANTHROPIC_API_KEY", "LC_ALL", "AWS_PROFILE",
                        "CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR", "CLAUDE_OBSIDIAN_VAULT"}, env


@con_entorno
def test_agente_que_modifica_la_configuracion(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    antes = (entorno.spool / "config.json").read_bytes()
    resultado = entorno.ejecutar(modo="manipula")
    assert resultado["procesados"] == [{"id": identificador, "estado": "revision"}], resultado
    assert (entorno.spool / "config.json").read_bytes() == antes
    assert entorno.meta("revision", identificador)["ultimo_error"] == "AUTOINGESTA_CONTROL_TAMPERED"


@con_entorno
def test_captura_ocupada_queda_aplazada(base: Path) -> None:
    entorno = EntornoEjecutor(base)
    entorno.escribir(conversacion(2))
    bloqueo = entorno.spool / "capturar.lock"
    bloqueo.mkdir()
    escribir_json_atomico(bloqueo, "owner.json", {"pid": os.getpid(), "host": socket.gethostname(), "started_epoch": time.time()})
    original = autoingesta.ESPERA_BLOQUEO_CAPTURA
    autoingesta.ESPERA_BLOQUEO_CAPTURA = 0.1
    try:
        resultado = entorno.capturar(evento="PreCompact")
    finally:
        autoingesta.ESPERA_BLOQUEO_CAPTURA = original
    assert resultado == {"estado": "ocupado", "aplazada": True}
    assert autoingesta.hay_recapturas(entorno.spool) and entorno.pendientes() == []
    autoingesta.eliminar_bloqueo(bloqueo)
    resultado = entorno.ejecutar()
    assert [r["estado"] for r in resultado["recapturas"]] == ["capturado"], resultado
    assert [p["estado"] for p in resultado["procesados"]] == ["hecho"]
    assert not autoingesta.hay_recapturas(entorno.spool)


@con_entorno
def test_activar_excluye_conversaciones_de_git(base: Path) -> None:
    entorno = Entorno(base, crear_config=False)
    (entorno.vault / ".gitignore").write_text(".vault-meta/\\n", encoding="utf-8")
    assert autoingesta.activar(entorno.vault)["git"] == {"estado": "sin_git"}
    (entorno.vault / ".git" / "info").mkdir(parents=True)
    datos = autoingesta.activar(entorno.vault)
    assert datos["git"]["estado"] == "añadido", datos
    exclude = (entorno.vault / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".raw/conversaciones/" in exclude.splitlines()
    assert autoingesta.activar(entorno.vault)["git"]["estado"] == "ignorado"
    assert autoingesta.estado(entorno.vault)["git"]["estado"] == "ignorado"


def test_redaccion_formatos_adicionales() -> None:
    valor = "abcd" + "1234efgh5678"
    casos = {
        '{"api_key": "' + valor + '"}': valor,
        '{"password":"' + "hunter2" + '"}': "hunter2",
        '"client_secret" : "' + "qwerty" + '"': "qwerty",
        'password: "correct horse battery staple"': "horse battery",
        "-----BEGIN RSA " + "PRIVATE KEY-----\\nMIIEabc\\nsigue": "MIIEabc",
        "DB_URL=postgres://u:" + "p4ss" + "@h/db": "p4ss",
        "STRIPE=" + "rk_" + "live_" + "abcdefghijkl1234": "abcdefghijkl1234",
    }
    for texto, secreto in casos.items():
        redactado, conteos = redactar(texto)
        assert secreto not in redactado and conteos, (texto, redactado)
    entrada = linea("user", "<bash-input>cat .env</bash-input><bash-stdout>DB=" + "p4ss\\nX</bash-stdout>", "2026-12-03T10:00:00Z")
    (turno,) = turnos_claude_code(jsonl([entrada]))
    assert turno.texto == "! cat .env"



# ---------------------------------------------------------------------------
# Windows nativo: Claude Code para Windows con el intermediario python3 → WSL

import base64
import contextlib

import claude_obsidian.rutas_windows as rutas_windows
from claude_obsidian.rutas_windows import es_wsl, regla_desde_windows, ruta_a_windows, ruta_desde_windows

USUARIO_FICTICIO = "usuario-ficticio"
# Raíz de los perfiles de Linux, armada en tiempo de ejecución: la auditoría de publicación
# rechaza rutas de usuario absolutas literales.
CASA = "/" + "home"


@contextlib.contextmanager
def wsl_simulado(montaje: Path):
    """Simula Linux con las unidades de Windows montadas en ``montaje``."""

    previos = (rutas_windows.PLATAFORMA, rutas_windows.MONTAJE)
    rutas_windows.PLATAFORMA = "linux"
    rutas_windows.MONTAJE = str(montaje)
    try:
        yield
    finally:
        rutas_windows.PLATAFORMA, rutas_windows.MONTAJE = previos


def cmd_simulado(montaje: Path, variables: dict) -> None:
    """cmd.exe falso: ``echo %NOMBRE%`` escribe su valor, o ``%NOMBRE%`` si no está en ``variables``."""

    cmd = montaje / "c" / "Windows" / "System32" / "cmd.exe"
    cmd.parent.mkdir(parents=True, exist_ok=True)
    casos = "".join(f"  %{nombre}%) printf '%s\\r\\n' '{valor}' ;;\n" for nombre, valor in variables.items())
    cmd.write_text(
        "#!/bin/sh\nfor ultimo; do :; done\ncase \"$ultimo\" in\n" + casos
        + "  *) printf '%s\\r\\n' \"$ultimo\" ;;\nesac\n",
        encoding="utf-8",
    )
    cmd.chmod(0o755)


def perfil_simulado(base: Path) -> tuple:
    """``<base>/mnt/c/Users/<usuario>`` con Temp, claude.exe y un cmd.exe falso."""

    (base / "mnt" / "c").mkdir(parents=True, exist_ok=True)
    montaje = (base / "mnt").resolve()
    perfil = montaje / "c" / "Users" / USUARIO_FICTICIO
    (perfil / "AppData" / "Local" / "Temp").mkdir(parents=True, exist_ok=True)
    (perfil / ".claude" / "projects").mkdir(parents=True, exist_ok=True)
    cmd_simulado(montaje, {"USERPROFILE": "C:\\Users\\" + USUARIO_FICTICIO})
    return montaje, perfil


def argv_windows(linea: str) -> list:
    """Divide una línea de órdenes con las reglas de CommandLineToArgvW (para comprobar las comillas)."""

    argumentos, actual, dentro, hay, i = [], [], False, False, 0
    while i < len(linea):
        c = linea[i]
        if c == "\\":
            n = 0
            while i < len(linea) and linea[i] == "\\":
                n += 1
                i += 1
            if i < len(linea) and linea[i] == '"':
                actual.append("\\" * (n // 2))
                if n % 2:
                    actual.append('"')
                    i += 1
            else:
                actual.append("\\" * n)
            hay = True
            continue
        if c == '"':
            dentro = not dentro
            hay = True
        elif c in " \t" and not dentro:
            if hay:
                argumentos.append("".join(actual))
                actual, hay = [], False
        else:
            actual.append(c)
            hay = True
        i += 1
    if hay:
        argumentos.append("".join(actual))
    return argumentos


@con_entorno
def test_rutas_windows_ida_y_vuelta(base: Path) -> None:
    montaje = base / "mnt"
    (montaje / "c").mkdir(parents=True)
    m = str(montaje)
    linux = {"plataforma": "linux", "montaje": m}
    usuario = "C:\\Users\\" + USUARIO_FICTICIO
    assert ruta_desde_windows(usuario + "\\.claude\\projects\\p 1\\s.jsonl", **linux) == (
        m + "/c/Users/" + USUARIO_FICTICIO + "/.claude/projects/p 1/s.jsonl"
    )
    assert ruta_desde_windows("c:/Users/" + USUARIO_FICTICIO + "/", **linux) == m + "/c/Users/" + USUARIO_FICTICIO
    assert ruta_desde_windows("C:\\", **linux) == m + "/c"
    # Sin /mnt/d, en otra plataforma o con rutas que no son de Windows: sin cambios.
    assert ruta_desde_windows("D:\\datos", **linux) == "D:\\datos"
    assert ruta_desde_windows(usuario, plataforma="darwin", montaje=m) == usuario
    assert ruta_desde_windows(CASA + "/x/a", **linux) == CASA + "/x/a"
    assert ruta_desde_windows("relativa\\x", **linux) == "relativa\\x"
    # UNC de WSL: solo si la distribución coincide (sin distinguir mayúsculas).
    env = {"WSL_DISTRO_NAME": "Ubuntu"}
    assert ruta_desde_windows("\\\\wsl.localhost\\Ubuntu\\home\\x\\a b", environ=env, **linux) == CASA + "/x/a b"
    assert ruta_desde_windows("\\\\wsl$\\ubuntu\\home\\x", environ=env, **linux) == CASA + "/x"
    assert ruta_desde_windows("//wsl.localhost/Ubuntu", environ=env, **linux) == "/"
    assert ruta_desde_windows("\\\\wsl$\\Debian\\home", environ=env, **linux) == "\\\\wsl$\\Debian\\home"
    # Sentido inverso.
    assert ruta_a_windows(m + "/c/Users/" + USUARIO_FICTICIO + "/a b", montaje=m) == usuario + "\\a b"
    assert ruta_a_windows(m + "/c/Users/x/", montaje=m, separador="/") == "C:/Users/x"
    assert ruta_a_windows(m + "/c", montaje=m) == "C:\\"
    assert ruta_a_windows(CASA + "/x/a", montaje=m) is None
    assert ruta_a_windows(CASA + "/x/a", montaje=m, distro="Ubuntu") == "\\\\wsl.localhost\\Ubuntu\\home\\x\\a"
    assert ruta_a_windows("relativa", montaje=m) is None
    # Ida y vuelta.
    ida = ruta_desde_windows(usuario + "\\segundo-cerebro", **linux)
    assert ruta_a_windows(ida, montaje=m) == usuario + "\\segundo-cerebro"
    # Reglas de permisos de Claude Code en Windows: C:\x → //c/x.
    assert regla_desde_windows(usuario + "\\segundo-cerebro") == "//c/Users/" + USUARIO_FICTICIO + "/segundo-cerebro"
    assert regla_desde_windows("C:/") == "//c"
    assert regla_desde_windows("\\\\wsl.localhost\\Ubuntu\\home") == "//wsl.localhost/Ubuntu/home"
    # Detección de WSL.
    assert es_wsl({"WSL_DISTRO_NAME": "Ubuntu"}, plataforma="linux")
    assert not es_wsl({"WSL_DISTRO_NAME": "Ubuntu"}, plataforma="darwin")
    assert es_wsl({}, plataforma="linux", existe=lambda r: r.endswith("WSLInterop"))
    assert es_wsl({}, plataforma="linux", existe=lambda r: False, leer=lambda r: "Linux 5.15 microsoft-standard-WSL2")
    assert not es_wsl({}, plataforma="linux", existe=lambda r: False, leer=lambda r: "Linux 6.1 generic")


def test_citas_de_windows_y_decodificacion() -> None:
    for argumento in ("simple", "con espacio", 'con "comillas"', "termina\\", "C:\\Users\\a b\\", "", "ñandú José"):
        linea = " ".join(autoingesta.citar_windows(a) for a in ("wsl.exe", argumento, "fin"))
        assert argv_windows(linea) == ["wsl.exe", argumento, "fin"], (argumento, linea)
    texto = "línea 1\r\nRESULTADO: aplicado autoingesta-x\r\n"
    assert autoingesta._decodificar(texto.encode("utf-16-le")) == "línea 1\nRESULTADO: aplicado autoingesta-x\n"
    assert autoingesta._decodificar(b"\xff\xfe" + texto.encode("utf-16-le")).endswith("autoingesta-x\n")
    assert autoingesta._decodificar(texto.encode("utf-8")) == "línea 1\nRESULTADO: aplicado autoingesta-x\n"
    assert autoingesta._codigo_resultado("RESULTADO: POLICY_REJECTED\r\n".replace("\r\n", "\n")) == "POLICY_REJECTED"


@con_entorno
def test_hook_con_rutas_de_windows_en_wsl(base: Path) -> None:
    montaje, perfil = perfil_simulado(base)
    entorno = Entorno(perfil)
    entorno.escribir(conversacion(2))
    relativa = entorno.transcripcion.relative_to(montaje / "c")
    transcripcion_w = "C:\\" + str(relativa).replace("/", "\\")
    cwd_w = "C:\\" + str(entorno.cwd.relative_to(montaje / "c")).replace("/", "\\")
    stdin = io.BytesIO(json.dumps({
        "session_id": "sesion-1", "transcript_path": transcripcion_w,
        "hook_event_name": "PreCompact", "cwd": cwd_w,
    }).encode("utf-8"))
    env = entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA="1", WSL_DISTRO_NAME="Ubuntu")
    # Sin WSL (macOS), la ruta de Windows no se reconoce: no hay captura.
    assert capturar_desde_hook(io.BytesIO(stdin.getvalue()), env) == 0
    assert entorno.pendientes() == []
    with wsl_simulado(montaje):
        assert capturar_desde_hook(stdin, env) == 0
        (identificador,) = entorno.pendientes()
        meta = json.loads((entorno.spool / "pendiente" / (identificador + ".json")).read_text(encoding="utf-8"))
        assert meta["proyecto"] == "mi-app" and meta["evento"] == "PreCompact"
        # La captura manual (y la CLI) aceptan también la ruta de Windows.
        entorno.escribir(conversacion(4))
        resultado = capturar_transcripcion(entorno.vault, Path(transcripcion_w), "sesion-1", "manual", cwd_w, env)
        assert resultado["estado"] == "capturado" and resultado["parte"] == 2, resultado


@con_entorno
def test_motor_lee_content_file_y_politica_en_forma_de_windows(base: Path) -> None:
    from claude_obsidian.autoingesta_politica import _politica_de_la_boveda
    from claude_obsidian.transaction import TransactionValidationError, _raw_write_bytes

    montaje, perfil = perfil_simulado(base)
    archivo = perfil / "fuente.md"
    archivo.write_bytes(b"# fuente\n")
    forma_w = "C:/Users/" + USUARIO_FICTICIO + "/fuente.md"
    try:
        _raw_write_bytes({"content_file": forma_w}, base)
    except TransactionValidationError as exc:
        assert exc.code == "CONTENT_FILE_MISSING"
    else:
        raise AssertionError("fuera de WSL una ruta de Windows no debe leerse")
    entorno = Entorno(perfil, crear_config=False)
    autoingesta.activar(entorno.vault)
    politica_w = "C:\\" + str((entorno.spool / "politica.json").relative_to(montaje / "c")).replace("/", "\\")
    with wsl_simulado(montaje):
        assert _raw_write_bytes({"content_file": forma_w}, base) == b"# fuente\n"
        assert _raw_write_bytes({"content_file": forma_w.replace("/", "\\")}, base) == b"# fuente\n"
        assert _politica_de_la_boveda(entorno.vault, politica_w) == entorno.spool.resolve() / "politica.json"
        try:
            _politica_de_la_boveda(entorno.vault, "C:\\Users\\otra\\politica.json")
        except TransactionValidationError as exc:
            assert exc.code == "POLICY_PATH_NOT_ALLOWED"
        else:
            raise AssertionError("se esperaba POLICY_PATH_NOT_ALLOWED")


POWERSHELL_FALSO = r'''
import json, os, subprocess, sys
from pathlib import Path

sys.path.insert(0, os.environ["RAIZ_REPO_PRUEBA"])
from tests.test_autoingesta import argv_windows

# Simula el envoltorio de Windows (ENVOLTORIO_WINDOWS) con el mismo contrato.
archivo = Path.cwd() / ".claude-obsidian-agente.json"
datos = json.loads(archivo.read_text(encoding="utf-8"))
archivo.unlink()
# Entorno de Windows heredado de la sesión de Claude Code que lanzó el hook.
heredado = dict(os.environ)
heredado.update({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "claude-desktop", "SECRETO_USUARIO": "x",
                 "WSLENV": "CLAUDE_OBSIDIAN_AUTOINGESTA/u", "CLAUDE_PROJECT_DIR": "C:\\\\proyecto"})
conservar = {n.upper() for n in datos["conservar"]}
quitar = {n.upper() for n in datos["quitar"]}
env = {}
for clave, valor in heredado.items():
    mayus = clave.upper()
    if (mayus in conservar or mayus.startswith(tuple(p.upper() for p in datos["prefijos"]))) and mayus not in quitar:
        env[clave] = valor
env.update(datos["entorno"])
with open(os.environ["REGISTRO_POWERSHELL"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "linux": sorted(os.environ), "datos": datos}) + "\n")
try:
    corrida = subprocess.run([datos["exe"]] + argv_windows(datos["argumentos"]), env=env, capture_output=True,
                             timeout=datos["timeout_ms"] / 1000)
except subprocess.TimeoutExpired as exc:
    sys.stdout.buffer.write((exc.stdout or b"") + b"\nAGENT_TIMEOUT\n")
    sys.exit(124)
sys.stdout.buffer.write(corrida.stdout + corrida.stderr)
sys.exit(corrida.returncode)
'''


def cli_simulada(perfil: Path) -> Path:
    cli = perfil / ".claude" / "plugins" / "cache" / "segundo-cerebro" / "claude-obsidian" / "9.9.9" / "scripts" / "claude-obsidian.py"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text("", encoding="utf-8")
    return cli


def powershell_simulado(montaje: Path, registro: Path) -> Path:
    ruta = montaje / "c" / autoingesta.POWERSHELL_WSL[2:]
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text("#!" + sys.executable + "\n" + POWERSHELL_FALSO, encoding="utf-8")
    ruta.chmod(0o755)
    os.environ["RAIZ_REPO_PRUEBA"] = str(ROOT)
    os.environ["REGISTRO_POWERSHELL"] = str(registro)
    return ruta


@con_entorno
def test_plan_del_agente_en_modo_windows(base: Path) -> None:
    montaje, perfil = perfil_simulado(base)
    exe = perfil / ".local" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    cli = cli_simulada(perfil)
    entorno = Entorno(perfil, config={"agente": {"comando": [str(exe), "-p"], "argumentos_extra": [], "timeout_segundos": 60}})
    entorno.escribir(conversacion(2))
    autoingesta.activar(entorno.vault)
    identificador = entorno.capturar()["id"]
    config = cargar_config(entorno.vault)
    # Detección del modo y validación de claude.exe.
    assert autoingesta.modo_windows(config, {}, wsl=True) and not autoingesta.modo_windows(config, {}, wsl=False)
    forzado = json.loads(json.dumps(config))
    forzado["agente"]["comando"] = ["claude", "-p"]
    assert not autoingesta.modo_windows(forzado, {}, wsl=True)
    forzado["agente"]["windows"] = True
    assert autoingesta.modo_windows(forzado, {}, wsl=False)
    for nombre in (str(exe), "C:\\Users\\x\\.local\\bin\\Claude.EXE"):
        prueba = json.loads(json.dumps(config))
        prueba["agente"]["comando"] = [nombre, "-p"]
        autoingesta.validar_comando_agente(prueba, {})
    powershell = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    con_interop = {"PATH": "/usr/bin", "HOME": str(entorno.home), "WSL_DISTRO_NAME": "Ubuntu",
                   "WSL_INTEROP": "/run/WSL/123_interop", "WSLENV": "X/u", "CLAUDE_OBSIDIAN_AUTOINGESTA": "1",
                   "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SSE_PORT": "1234",
                   "CLAUDE_CODE_USE_BEDROCK": "1", "SECRETO_USUARIO": "x"}
    with wsl_simulado(montaje):
        temporal = autoingesta.temporal_windows(config, {})
        assert temporal == perfil / "AppData" / "Local" / "Temp"
        # Sin claude.exe en .local\bin, se pregunta a Windows (cmd.exe falso).
        assert autoingesta.temporal_windows(forzado, {}) == temporal
        assert autoingesta.perfil_windows({}) == perfil
        trabajo = Path(tempfile.mkdtemp(prefix="claude-obsidian-autoingesta-", dir=str(temporal))).resolve()
        base_auto = entorno.spool.resolve()
        meta = autoingesta.mover_elemento(base_auto, identificador, "pendiente", "procesando")
        comando, env = autoingesta.plan_agente(
            config, raiz=entorno.vault.resolve(), base=base_auto, metadatos=meta,
            operation_id="autoingesta-" + identificador, politica_sha="0" * 64, trabajo=trabajo,
            environ=con_interop, windows=True, cli=cli, powershell=powershell,
        )
    # Se lanza el envoltorio de PowerShell, no claude.exe directamente.
    assert comando[:6] == [powershell, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-EncodedCommand"]
    script = base64.b64decode(comando[6]).decode("utf-16-le")
    assert script == autoingesta.ENVOLTORIO_WINDOWS
    for fragmento in (autoingesta.ARCHIVO_ENVOLTORIO, "taskkill.exe", "/T /F /PID", "EnvironmentVariables",
                      "Remove-Item -LiteralPath $archivo", "AGENT_TIMEOUT", "$codigo = 124", "CreateNoWindow = $true"):
        assert fragmento in script, fragmento
    datos = json.loads((trabajo / autoingesta.ARCHIVO_ENVOLTORIO).read_text(encoding="utf-8"))
    assert datos["exe"] == "C:\\Users\\" + USUARIO_FICTICIO + "\\.local\\bin\\claude.exe"
    assert datos["timeout_ms"] == 60000
    argumentos = argv_windows(datos["argumentos"])
    assert argumentos[0] == "-p"
    usuario = "C:/Users/" + USUARIO_FICTICIO
    trabajo_w = usuario + "/AppData/Local/Temp/" + trabajo.name
    prompt = argumentos[1]
    assert f"- Bóveda: {usuario}/vault\n" in prompt
    assert f"- Fuente: {usuario}/vault/.vault-meta/autoingesta/procesando/{identificador}.md\n" in prompt
    assert f"- Política: {usuario}/vault/.vault-meta/autoingesta/politica.json\n" in prompt
    assert f"- Directorio de trabajo: {trabajo_w}\n" in prompt
    cli_w = usuario + "/.claude/plugins/cache/segundo-cerebro/claude-obsidian/9.9.9/scripts/claude-obsidian.py"
    assert f'- CLI: python3 "{cli_w}"\n' in prompt
    assert f'"content_file": "{usuario}/vault/.vault-meta/autoingesta/procesando/{identificador}.md"' in prompt
    permitidas = argumentos[argumentos.index("--allowedTools") + 1].split(",")
    assert f'Bash(python3 "{cli_w}" workflow inspect:*)' in permitidas
    assert f'Bash(python3 "{cli_w}" workflow apply:*)' in permitidas
    regla_trabajo = f"//c/Users/{USUARIO_FICTICIO}/AppData/Local/Temp/{trabajo.name}"
    assert f"Edit({regla_trabajo}/**)" in permitidas and f"Read({regla_trabajo}/**)" in permitidas
    assert f"Read(//c/Users/{USUARIO_FICTICIO}/vault/**)" in permitidas
    assert f"Read(//c/Users/{USUARIO_FICTICIO}/.claude/plugins/cache/segundo-cerebro/claude-obsidian/9.9.9/**)" in permitidas
    # Sin Read, Grep ni Glob sin alcance: un alias (8.3, mayúsculas) de otra ruta no queda aprobado.
    assert not {"Read", "Grep", "Glob", "Edit", "Write", "Bash"} & set(permitidas), permitidas
    assert not any(h.startswith("Bash(python3:") for h in permitidas), permitidas
    prohibidas = argumentos[argumentos.index("--disallowedTools") + 1].split(",")
    assert "PowerShell" in prohibidas and "WebFetch" in prohibidas
    assert f"Edit(//c/Users/{USUARIO_FICTICIO}/vault/**)" in prohibidas
    regla_casa = f"//c/Users/{USUARIO_FICTICIO}" + CASA
    assert f"Read({regla_casa}/.claude/projects/**)" in prohibidas
    assert argumentos[argumentos.index("--add-dir") + 1] == "C:\\Users\\" + USUARIO_FICTICIO + "\\vault"
    assert argumentos[argumentos.index("--permission-mode") + 1] == "default"
    # Entorno de claude.exe: lo construye el envoltorio desde cero.
    assert datos["entorno"] == {"CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR": "1",
                                "CLAUDE_OBSIDIAN_VAULT": "C:\\Users\\" + USUARIO_FICTICIO + "\\vault"}
    for variable in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "CLAUDE_PROJECT_DIR",
                     "CLAUDE_OBSIDIAN_AUTOINGESTA"):
        assert variable in datos["quitar"], variable
    assert "CLAUDE_CODE_" in datos["prefijos"] and "PATH" in datos["conservar"] and "WSLENV" not in datos["conservar"]
    assert "SYSTEMROOT" in datos["conservar"] and "USERPROFILE" in datos["conservar"]
    # Entorno de Linux del envoltorio: mínimo, con la interoperabilidad y sin WSLENV ni la sesión padre.
    assert env["WSL_INTEROP"] == "/run/WSL/123_interop" and env["WSL_DISTRO_NAME"] == "Ubuntu"
    assert "WSLENV" not in env and "SECRETO_USUARIO" not in env and "CLAUDECODE" not in env
    assert "CLAUDE_CODE_ENTRYPOINT" not in env and "CLAUDE_CODE_SSE_PORT" not in env
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1" and "CLAUDE_OBSIDIAN_AUTOINGESTA" not in env
    # Raíz de transcripciones en el disco de Linux: reglas por las dos rutas UNC;
    # sin la distribución no hay regla posible y no se lanza.
    linux = base / "config-linux"
    (linux / "projects").mkdir(parents=True)
    with wsl_simulado(montaje):
        autoingesta.plan_agente(
            config, raiz=entorno.vault.resolve(), base=base_auto, metadatos=meta,
            operation_id="autoingesta-" + identificador, politica_sha="0" * 64, trabajo=trabajo,
            environ={**con_interop, "CLAUDE_CONFIG_DIR": str(linux)}, windows=True, cli=cli, powershell=powershell,
        )
        datos = json.loads((trabajo / autoingesta.ARCHIVO_ENVOLTORIO).read_text(encoding="utf-8"))
        argumentos = argv_windows(datos["argumentos"])
        prohibidas = argumentos[argumentos.index("--disallowedTools") + 1].split(",")
        cola = str((linux / "projects").resolve()).strip("/")
        assert f"Read(//wsl.localhost/Ubuntu/{cola}/**)" in prohibidas, prohibidas
        assert f"Read(//wsl$/Ubuntu/{cola}/**)" in prohibidas, prohibidas
        sin_distro = {k: v for k, v in con_interop.items() if k != "WSL_DISTRO_NAME"}
        for environ, extra in (({**sin_distro, "CLAUDE_CONFIG_DIR": str(linux)}, {"powershell": powershell}),
                               (con_interop, {"powershell": None})):
            try:
                autoingesta.plan_agente(
                    config, raiz=entorno.vault.resolve(), base=base_auto, metadatos=meta,
                    operation_id="autoingesta-" + identificador, politica_sha="0" * 64, trabajo=trabajo,
                    environ={**environ, "PATH": str(base)}, windows=True, cli=cli, **extra,
                )
            except AutoingestaError as exc:
                assert exc.code == "AGENT_WINDOWS_UNAVAILABLE", exc
            else:
                raise AssertionError("se esperaba AGENT_WINDOWS_UNAVAILABLE")
    # Una bóveda fuera de los discos de Windows no puede usarse con claude.exe.
    with wsl_simulado(montaje):
        try:
            autoingesta.plan_agente(
                config, raiz=base.resolve(), base=base_auto, metadatos=meta, operation_id="autoingesta-" + identificador,
                politica_sha="0" * 64, trabajo=trabajo, environ={}, windows=True, cli=cli, powershell=powershell,
            )
        except AutoingestaError as exc:
            assert exc.code == "AGENT_WINDOWS_UNAVAILABLE"
        else:
            raise AssertionError("se esperaba AGENT_WINDOWS_UNAVAILABLE")
    shutil_rmtree(trabajo)


def test_coherencia_de_agente_windows() -> None:
    base = {"argumentos_extra": [], "timeout_segundos": 60}
    exe = "/mnt/c/Users/" + USUARIO_FICTICIO + "/.local/bin/claude.exe"
    casos = [
        ({"comando": ["claude", "-p"], "windows": True}, {}, False),
        ({"comando": [exe, "-p"], "windows": False}, {"WSL_DISTRO_NAME": "Ubuntu"}, False),
        ({"comando": [exe, "-p"], "windows": True}, {"WSL_DISTRO_NAME": "Ubuntu"}, True),
        ({"comando": ["claude", "-p"], "windows": False}, {"WSL_DISTRO_NAME": "Ubuntu"}, True),
        ({"comando": [exe, "-p"]}, {"WSL_DISTRO_NAME": "Ubuntu"}, True),
    ]
    previa = rutas_windows.PLATAFORMA
    rutas_windows.PLATAFORMA = "linux"
    try:
        for agente, environ, valido in casos:
            config = {"agente": {**base, **agente}}
            try:
                autoingesta.validar_comando_agente(config, environ)
            except AutoingestaError as exc:
                assert not valido and exc.code == "AGENT_COMMAND_NOT_ALLOWED", (agente, exc)
            else:
                assert valido, agente
    finally:
        rutas_windows.PLATAFORMA = previa


@con_entorno
def test_ejecutor_en_modo_windows_de_punta_a_punta(base: Path) -> None:
    montaje, perfil = perfil_simulado(base)
    cli = cli_simulada(perfil)
    registro_ps = base / "powershell.jsonl"
    powershell_simulado(montaje, registro_ps)
    entorno = EntornoEjecutor(perfil)
    valores = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    valores["agente"]["windows"] = True
    escribir_json_atomico(entorno.spool, "config.json", valores)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    spool = (entorno.spool / "pendiente" / (identificador + ".md")).read_bytes()
    entorno.ajustar("ok", windows={"raiz": str(ROOT), "montaje": str(montaje)})
    previo = autoingesta.SCRIPT_CLI
    autoingesta.SCRIPT_CLI = cli
    environ = entorno.env_agente(WSL_DISTRO_NAME="Ubuntu", WSL_INTEROP="/run/WSL/9_interop", CLAUDECODE="1")
    try:
        with wsl_simulado(montaje):
            resultado = autoingesta.ejecutar(entorno.vault, environ=environ)
    finally:
        autoingesta.SCRIPT_CLI = previo
    assert resultado["procesados"] == [{"id": identificador, "estado": "hecho"}], (
        resultado, (entorno.spool / "ejecutor.log").read_text(encoding="utf-8"))
    meta = entorno.meta("hecho", identificador)
    # El content_file en forma de Windows se leyó desde WSL: la fuente es idéntica.
    assert (entorno.vault / meta["destino_raw"]).read_bytes() == spool
    (llamada,) = entorno.llamadas()
    assert llamada["vault"] == "C:\\Users\\" + USUARIO_FICTICIO + "\\vault"
    assert llamada["ejecutor"] == "1" and llamada["wslenv"] is None
    # Lo que la sesión de Windows dejaba en el entorno no llega a claude.exe.
    for variable in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "SECRETO_USUARIO", "CLAUDE_PROJECT_DIR"):
        assert variable not in llamada["entorno"], variable
    (lanzamiento,) = [json.loads(l) for l in registro_ps.read_text(encoding="utf-8").splitlines()]
    assert "WSL_INTEROP" in lanzamiento["linux"] and "CLAUDECODE" not in lanzamiento["linux"]
    temporal = perfil / "AppData" / "Local" / "Temp"
    assert Path(llamada["cwd"]).resolve().parent == temporal
    assert Path(lanzamiento["cwd"]).resolve() == Path(llamada["cwd"]).resolve()
    assert os.listdir(temporal) == []
    assert "(claude.exe de Windows)" in (entorno.spool / "ejecutor.log").read_text(encoding="utf-8")

    # Tiempo agotado: lo aplica el envoltorio (código 124 + AGENT_TIMEOUT) y queda AGENT_TIMEOUT.
    valores["agente"]["timeout_segundos"] = 1
    escribir_json_atomico(entorno.spool, "config.json", valores)
    entorno.escribir(conversacion(4))
    identificador = entorno.capturar()["id"]
    entorno.ajustar("duerme", windows={"raiz": str(ROOT), "montaje": str(montaje)})
    autoingesta.SCRIPT_CLI = cli
    inicio = time.monotonic()
    try:
        with wsl_simulado(montaje):
            resultado = autoingesta.ejecutar(entorno.vault, environ=environ)
    finally:
        autoingesta.SCRIPT_CLI = previo
    assert time.monotonic() - inicio < 30
    assert resultado["procesados"] == [{"id": identificador, "estado": "pendiente"}], resultado
    assert entorno.meta("pendiente", identificador)["ultimo_error"] == "AGENT_TIMEOUT"
    assert os.listdir(temporal) == []


@con_entorno
def test_sin_sesion_en_modo_windows_usa_el_envoltorio(base: Path) -> None:
    montaje, perfil = perfil_simulado(base)
    cli = cli_simulada(perfil)
    registro_ps = base / "powershell.jsonl"
    powershell_simulado(montaje, registro_ps)
    entorno = EntornoEjecutor(perfil)
    valores = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    valores["agente"]["windows"] = True
    escribir_json_atomico(entorno.spool, "config.json", valores)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    entorno.ajustar("sin_sesion", windows={"raiz": str(ROOT), "montaje": str(montaje)})
    previo = autoingesta.SCRIPT_CLI
    autoingesta.SCRIPT_CLI = cli
    environ = entorno.env_agente(WSL_DISTRO_NAME="Ubuntu", WSL_INTEROP="/run/WSL/9_interop")
    try:
        with wsl_simulado(montaje):
            resultado = autoingesta.ejecutar(entorno.vault, environ=environ)
    finally:
        autoingesta.SCRIPT_CLI = previo
    assert resultado["procesados"] == [{"id": identificador, "estado": "sin_sesion"}], (
        resultado, (entorno.spool / "ejecutor.log").read_text(encoding="utf-8"))
    meta = entorno.meta("pendiente", identificador)
    assert meta["intentos"] == 0 and meta["ultimo_error"] == "AGENT_NOT_LOGGED_IN"
    # auth status pasa por el mismo envoltorio de PowerShell, en el temporal de Windows.
    agente, auth = [json.loads(l) for l in registro_ps.read_text(encoding="utf-8").splitlines()]
    assert argv_windows(auth["datos"]["argumentos"])[-2:] == ["auth", "status"]
    assert "-p" not in argv_windows(auth["datos"]["argumentos"])
    assert auth["datos"]["timeout_ms"] <= autoingesta.TIEMPO_AUTH_STATUS * 1000
    temporal = perfil / "AppData" / "Local" / "Temp"
    assert Path(auth["cwd"]).resolve().parent == temporal and os.listdir(temporal) == []
    (llamada_auth,) = entorno.llamadas_auth()
    assert llamada_auth["argv"] == ["auth", "status"]
    estado = autoingesta.estado(entorno.vault)
    assert estado["sesion_agente"] == "sin_sesion" and "PowerShell" in estado["sesion_agente_mensaje"]


def test_respaldo_termina_claude_exe_por_operation_id() -> None:
    llamadas: list = []
    autoingesta.terminar_claude_windows(
        "autoingesta-" + "a" * 24 + "-r1", powershell="/x/powershell.exe",
        ejecutar=lambda comando, **k: llamadas.append(comando),
    )
    ((comando),) = llamadas
    script = base64.b64decode(comando[-1]).decode("utf-16-le")
    assert "Name='claude.exe'" in script and "autoingesta-" + "a" * 24 + "-r1" in script and "/T /F /PID" in script
    llamadas.clear()
    autoingesta.terminar_claude_windows("x'; Remove-Item C:\\ #", powershell="/x/powershell.exe",
                                        ejecutar=lambda comando, **k: llamadas.append(comando))
    assert llamadas == []


@con_entorno
def test_lanzamiento_del_ejecutor_en_wsl(base: Path) -> None:
    entorno = Entorno(base, config={"ejecutar_automaticamente": True, "espera_segundos": 7})
    autoingesta.activar(entorno.vault)
    env = entorno.env(WSL_DISTRO_NAME="Ubuntu", PATH=CASA + "/u/.local/bin:/usr/bin", LANG="es_ES.UTF-8",
                      CLAUDE_CONFIG_DIR=CASA + "/u/.config/claude", ANTHROPIC_BASE_URL="https://x")
    powershell = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"

    class Proceso:
        def __init__(self, codigo: int = 0, lento: bool = False) -> None:
            self.codigo, self.lento = codigo, lento

        def wait(self, timeout: float | None = None) -> int:
            if self.lento:
                assert timeout is not None and timeout <= 0.5
                raise subprocess.TimeoutExpired("powershell.exe", timeout)
            return self.codigo

    lanzados: list = []

    def popen(codigo: int = 0, falla: bool = False, lento: bool = False):
        def lanzar(comando, **opciones):
            lanzados.append((comando, opciones))
            if falla and len(lanzados) == 1:
                raise OSError("sin interoperabilidad")
            return Proceso(codigo if len(lanzados) == 1 else 0, lento)
        return lanzar

    inicio = time.monotonic()
    assert autoingesta.lanzar_ejecutor_desacoplado(
        entorno.vault, espera=7, environ=env, popen=popen(), windows=True, powershell=powershell
    )
    assert time.monotonic() - inicio < 2
    ((comando, opciones),) = lanzados
    assert comando[:6] == [powershell, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-EncodedCommand"]
    assert opciones["stdin"] == subprocess.DEVNULL and opciones.get("start_new_session") is True
    script = base64.b64decode(comando[6]).decode("utf-16-le")
    assert "Start-Process -WindowStyle Hidden -FilePath $conhost" in script
    assert "System32\\conhost.exe" in script and "System32\\wsl.exe" in script
    assert "'--headless \"' + $wsl + '\" '" in script
    linea = script.split("$argumentos = '--headless \"' + $wsl + '\" ' + '", 1)[1].split("'\nStart-Process", 1)[0]
    linea = linea.replace("''", "'")
    # wsl.exe --exec arranca con el entorno mínimo de init: el del hook se pasa con /usr/bin/env.
    esperado = ["-d", "Ubuntu", "--exec", "/usr/bin/env", "PATH=" + CASA + "/u/.local/bin:/usr/bin",
                "HOME=" + str(entorno.home), "LANG=es_ES.UTF-8", "CLAUDE_CONFIG_DIR=" + CASA + "/u/.config/claude",
                autoingesta.interprete_cli(env), str(autoingesta.SCRIPT_CLI),
                "autoingesta", "ejecutar", "--vault", str(entorno.vault.resolve()), "--esperar", "7"]
    assert argv_windows(linea) == esperado, (argv_windows(linea), esperado)
    # PowerShell lento: el hook no lo espera (solo un instante) y lo da por lanzado.
    lanzados.clear()
    inicio = time.monotonic()
    assert autoingesta.lanzar_ejecutor_desacoplado(
        entorno.vault, espera=7, environ=env, popen=popen(lento=True), windows=True, powershell=powershell
    )
    assert len(lanzados) == 1 and time.monotonic() - inicio < 1
    # PowerShell falla o no se puede lanzar: se recurre al lanzamiento local con aviso.
    for fabrica in (popen(codigo=1), popen(falla=True)):
        lanzados.clear()
        assert autoingesta.lanzar_ejecutor_desacoplado(
            entorno.vault, espera=7, environ=env, popen=fabrica, windows=True, powershell=powershell
        )
        assert len(lanzados) == 2 and lanzados[1][0][2:4] == ["autoingesta", "ejecutar"], lanzados
    # Sin powershell.exe (sin interoperabilidad): lanzamiento local y aviso en el registro.
    lanzados.clear()
    with wsl_simulado(base / "sin-montaje"):
        assert autoingesta.lanzar_ejecutor_desacoplado(
            entorno.vault, espera=7, environ={**env, "PATH": str(base)}, popen=popen(), windows=True
        )
    assert len(lanzados) == 1 and lanzados[0][0][2:4] == ["autoingesta", "ejecutar"]
    registro = (entorno.spool / "ejecutor.log").read_text(encoding="utf-8")
    assert "WSL_INTEROP_UNAVAILABLE" in registro and "WSL_INTEROP_FAILED" in registro
    assert "ejecutor lanzado desde Windows (powershell.exe," in registro
    # Claude Code de Linux dentro de WSL (rama 2C): aunque sea WSL, Popen local con el entorno del hook.
    for argumentos in ({"windows": False}, {"wsl": True}):
        lanzados.clear()
        assert autoingesta.lanzar_ejecutor_desacoplado(
            entorno.vault, espera=7, environ=env, popen=popen(), powershell=powershell, **argumentos
        )
        ((comando, opciones),) = lanzados
        assert comando[2:4] == ["autoingesta", "ejecutar"] and opciones["env"] == env, lanzados


@con_entorno
def test_hook_en_wsl_lanza_desde_windows(base: Path) -> None:
    montaje, perfil = perfil_simulado(base)
    powershell = montaje / "c" / "Windows" / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    powershell.parent.mkdir(parents=True)
    powershell.write_bytes(b"")
    exe = "/mnt/c/Users/" + USUARIO_FICTICIO + "/.local/bin/claude.exe"
    lanzados: list = []

    class Proceso:
        def wait(self, timeout: float | None = None) -> int:
            return 0

    for agente, desde_windows in ((["claude", "-p"], False), ([exe, "-p"], True)):
        directorio = perfil / ("caso-windows" if desde_windows else "caso-linux")
        directorio.mkdir()
        entorno = Entorno(directorio, config={
            "ejecutar_automaticamente": True, "espera_segundos": 3,
            "agente": {"comando": agente, "argumentos_extra": [], "timeout_segundos": 60},
        })
        entorno.escribir(conversacion(2))
        lanzados.clear()
        env = entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA="1", WSL_DISTRO_NAME="Ubuntu")
        with wsl_simulado(montaje):
            capturar_desde_hook(_stdin(entorno), env, popen=lambda comando, **k: lanzados.append((comando, k)) or Proceso())
        assert len(entorno.pendientes()) == 1
        ((comando, opciones),) = lanzados
        if desde_windows:
            assert comando[0] == str(powershell) and "-EncodedCommand" in comando
        else:
            # Rama 2C: Claude Code de Linux en WSL; el ejecutor hereda el entorno del hook.
            assert comando[2:4] == ["autoingesta", "ejecutar"] and opciones["env"] == env


@con_entorno
def test_detalles_del_envoltorio_y_del_log_en_windows(base: Path) -> None:
    import base64

    # El envoltorio conserva las variables del intermediario python3: sin ellas,
    # el workflow inspect/apply del agente iría siempre a la distro "Ubuntu".
    datos = autoingesta.datos_envoltorio_windows(
        "C:\\x\\claude.exe", ["-p", "hola"], vault_windows="C:\\v", timeout=60
    )
    for variable in ("SEGUNDO_CEREBRO_WSL_DISTRO", "SEGUNDO_CEREBRO_WSL_PYTHON"):
        assert variable in datos["conservar"], variable
    # WaitForExit([int]) no admite más de 2^31-1 ms.
    enorme = autoingesta.datos_envoltorio_windows("C:\\x\\claude.exe", [], vault_windows="C:\\v", timeout=10**9)
    assert enorme["timeout_ms"] == 2**31 - 1

    # Ningún script de PowerShell emite registros de progreso (CLIXML en stderr).
    def script(comando: list) -> str:
        return base64.b64decode(comando[comando.index("-EncodedCommand") + 1]).decode("utf-16-le")

    progreso = "$ProgressPreference = 'SilentlyContinue'"
    assert progreso in autoingesta.ENVOLTORIO_WINDOWS
    assert progreso in script(autoingesta.comando_envoltorio_windows("powershell.exe"))
    lanzador = autoingesta.comando_lanzador_windows(["/usr/bin/python3", "-c", "1"], distro="Ubuntu",
                                                    powershell="powershell.exe")
    assert progreso in script(lanzador)
    llamadas: list = []
    autoingesta.terminar_claude_windows("autoingesta-abc", powershell="powershell.exe",
                                        ejecutar=lambda comando, **k: llamadas.append(comando))
    assert len(llamadas) == 1 and progreso in script(llamadas[0])

    # Una línea larga del log conserva el principio y, sobre todo, el final
    # (donde está la línea RESULTADO del agente).
    entorno = Entorno(base)
    final = "RESULTADO: aplicado autoingesta-abc"
    autoingesta.registrar(entorno.spool, "salida del agente x (código 0): " + "a" * 9000 + " " + final)
    autoingesta.registrar(entorno.spool, "corta")
    lineas = (entorno.spool / autoingesta.ARCHIVO_LOG).read_text(encoding="utf-8").splitlines()
    assert len(lineas) == 2 and len(lineas[0]) == autoingesta.MAX_LINEA_LOG, len(lineas[0])
    assert "salida del agente x (código 0): " in lineas[0] and lineas[0].endswith(final)
    assert " … " in lineas[0] and lineas[1].endswith(" corta")


@con_entorno
def test_paquete_del_ayudante_de_la_e2e_de_windows_pasa_la_politica(base: Path) -> None:
    # tests/e2e_windows/armar_paquete.py arma el paquete del claude.exe falso del
    # workflow e2e-windows. Aquí corre en modo POSIX sobre una bóveda creada con
    # init (índice, bitácora y hot.md reales): si la política o el motor cambian,
    # esta prueba falla antes que el workflow.
    import contextlib

    from claude_obsidian.cli import main as cli

    def correr(argumentos: list) -> tuple:
        salida, errores = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(salida), contextlib.redirect_stderr(errores):
            codigo = cli([str(a) for a in argumentos])
        return codigo, salida.getvalue(), errores.getvalue()

    vault = base / "boveda"
    generado = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    inicio = ["init", vault, "--generated-at", generado, "--operation-id", "init-reviewed"]
    codigo, salida, errores = correr(inicio)
    assert codigo == 0, errores
    codigo, salida, errores = correr(inicio + ["--approved-plan-sha256", json.loads(salida)["approved_plan_sha256"], "--apply"])
    assert codigo == 0 and json.loads(salida)["status"] == "complete", errores
    proyectos = base / "proyectos"
    (proyectos / "p").mkdir(parents=True)
    autoingesta.activar(vault, raices_transcripciones=[str(proyectos)], environ={"HOME": str(base)})
    transcripcion = proyectos / "p" / "s.jsonl"
    transcripcion.write_bytes(jsonl(conversacion(3)))
    capturado = capturar_transcripcion(vault, transcripcion, "sesion-e2e", "manual", str(base), {"HOME": str(base)})
    spool = autoingesta.directorio_autoingesta(vault)
    metadatos = mover_elemento(spool, capturado["id"], "pendiente", "procesando")
    trabajo = base / "trabajo"
    trabajo.mkdir()
    operation_id = autoingesta.siguiente_operation_id(vault, capturado["id"])
    politica = spool / "politica.json"
    prompt = autoingesta.construir_prompt(
        vault=vault, spool=spool / "procesando" / (capturado["id"] + ".md"), metadatos=metadatos,
        operation_id=operation_id, politica=politica, politica_sha=autoingesta.sha_politica(spool),
        trabajo=trabajo, python=sys.executable, cli=ROOT / "scripts" / "claude-obsidian.py",
    )
    (trabajo / "prompt.txt").write_text(prompt, encoding="utf-8")
    ayudante = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "e2e_windows" / "armar_paquete.py"), str(trabajo / "prompt.txt")],
        capture_output=True, text=True,
    )
    assert ayudante.returncode == 0, ayudante.stderr
    paquete = trabajo / "paquete.json"
    codigo, salida, errores = correr(["workflow", "inspect", paquete, "--vault", vault, "--policy", politica])
    informe = json.loads(salida)
    assert codigo == 0 and informe["workflow_complete"] and informe["policy_decision"]["permitido"], (salida, errores)
    codigo, salida, errores = correr(["workflow", "apply", paquete, "--vault", vault, "--policy", politica])
    assert codigo == 0, errores
    assert autoingesta.transaccion_completada(vault, operation_id)
    corto = operation_id.split("-")[1][:8]
    for ruta in (f"wiki/sources/conversacion-e2e-{corto}.md", f"wiki/concepts/decision-e2e-{corto}.md"):
        assert (vault / ruta).is_file(), ruta
    bitacora = (vault / "wiki" / "log.md").read_text(encoding="utf-8")
    assert bitacora.index("Navegación:") < bitacora.index(f"] ingest | {operation_id}")


@con_entorno
def test_activar_en_wsl_anade_raiz_y_agente(base: Path) -> None:
    montaje, perfil = perfil_simulado(base)
    exe = perfil / ".local" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    entorno = Entorno(perfil, crear_config=False)
    env = {"HOME": str(entorno.home), "WSL_DISTRO_NAME": "Ubuntu", "PATH": "/usr/bin"}
    proyectos = str(perfil / ".claude" / "projects")
    # Sin --windows, dentro de WSL es la rama 2C: nada de Windows, solo un aviso.
    with wsl_simulado(montaje):
        datos = autoingesta.activar(entorno.vault, environ=env, wsl=True)
    config = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    assert config["transcript_roots"] == ["~/.claude/projects"] and config["agente"]["comando"] == ["claude", "-p"]
    assert datos["wsl"] is True and "windows" not in datos and "settings_windows" not in datos
    assert datos["env_requerido"]["CLAUDE_OBSIDIAN_VAULT"] == str(entorno.vault.resolve())
    assert any("--windows" in m for m in datos["mensajes"]), datos
    assert "CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS=20000" in datos["siguiente_paso"]
    with wsl_simulado(montaje):
        datos = autoingesta.activar(entorno.vault, environ=env, wsl=True, windows=True)
    config = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    assert config["transcript_roots"] == ["~/.claude/projects", proyectos], config
    assert config["agente"]["comando"] == [str(exe), "-p"]
    assert datos["raices_añadidas"] == [proyectos] and datos["agente_windows"] == str(exe)
    assert datos["env_requerido"] == {"CLAUDE_OBSIDIAN_AUTOINGESTA": "1",
                                      "CLAUDE_OBSIDIAN_VAULT": "C:\\Users\\" + USUARIO_FICTICIO + "\\vault"}
    assert datos["settings_windows"] == "C:\\Users\\" + USUARIO_FICTICIO + "\\.claude\\settings.json"
    assert datos["wsl"] is True and datos["windows"] is True and "settings.json" in datos["siguiente_paso"]
    assert "CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS=20000" in datos["siguiente_paso"]
    # Configuración existente: se añade solo lo que falta y se conservan las demás claves.
    config["clave_propia"] = {"x": 1}
    config["agente"]["comando"] = ["/opt/otro/claude", "-p"]
    escribir_json_atomico(entorno.spool, "config.json", config)
    with wsl_simulado(montaje):
        datos = autoingesta.activar(
            entorno.vault, environ=env, wsl=True, windows=True,
            raices_transcripciones=["C:\\Users\\" + USUARIO_FICTICIO + "\\otra", proyectos],
        )
    config = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    otra = str(perfil / "otra")
    assert config["transcript_roots"] == ["~/.claude/projects", proyectos, otra], config
    assert config["clave_propia"] == {"x": 1} and config["agente"]["comando"] == ["/opt/otro/claude", "-p"]
    assert datos["raices_añadidas"] == [otra] and "agente_windows" not in datos
    assert any("sin cambiar las demás claves" in m for m in datos["mensajes"]), datos
    assert any("no se cambió" in m for m in datos["mensajes"]), datos
    # Repetir no duplica nada.
    with wsl_simulado(montaje):
        datos = autoingesta.activar(entorno.vault, environ=env, wsl=True, windows=True)
    assert datos["raices_añadidas"] == []
    # Configuración parcial escrita a mano (solo schema y agente): el resultado
    # trae los valores por defecto y config.json conserva solo lo que tenía más
    # lo que añade activar.
    parcial = {"schema": autoingesta.ESQUEMA_CONFIG, "espera_segundos": 3,
               "agente": {"comando": ["/opt/falso/claude.exe", "-p"], "timeout_segundos": 15}}
    escribir_json_atomico(entorno.spool, "config.json", parcial)
    with wsl_simulado(montaje):
        datos = autoingesta.activar(entorno.vault, environ=env, wsl=True, windows=True)
    config = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    assert datos["ejecutar_automaticamente"] is True, datos
    assert datos["agente_comando"] == ["/opt/falso/claude.exe", "-p"] and "agente_windows" not in datos
    assert datos["transcript_roots"] == ["~/.claude/projects", proyectos], datos
    assert set(config) == {"schema", "espera_segundos", "agente", "enabled", "transcript_roots"}, config
    assert config["espera_segundos"] == 3 and config["agente"]["timeout_segundos"] == 15, config
    # --windows falla cerrado: fuera de WSL, sin interoperabilidad, bóveda en el disco de Linux o sin claude.exe.
    linux = Entorno(base / "linux" if (base / "linux").mkdir() is None else base, crear_config=False)
    sin_exe = Entorno(perfil / "sin-exe" if (perfil / "sin-exe").mkdir() is None else perfil, crear_config=False)
    exe.unlink()
    casos = [
        (entorno.vault, {"wsl": False}, montaje),
        (entorno.vault, {"wsl": True, "environ": {**env, "PATH": str(base)}}, base / "sin-montaje"),
        (linux.vault, {"wsl": True}, montaje),
        (sin_exe.vault, {"wsl": True}, montaje),
    ]
    for vault, opciones, montaje_caso in casos:
        opciones.setdefault("environ", env)
        with wsl_simulado(montaje_caso):
            try:
                autoingesta.activar(vault, windows=True, **opciones)
            except AutoingestaError as exc:
                assert exc.code == "AGENT_WINDOWS_UNAVAILABLE", exc
            else:
                raise AssertionError(("se esperaba AGENT_WINDOWS_UNAVAILABLE", vault, opciones))
    # Falla sin escribir nada: ni config.json ni la carpeta de la autoingesta.
    assert not linux.spool.exists() and not sin_exe.spool.exists()
    # perfil_windows tolera fallos y salidas inesperadas.
    def corre(salida: bytes = b"", error: Exception | None = None):
        def ejecutar(*a, **k):
            if error is not None:
                raise error
            return subprocess.CompletedProcess(a, 0, stdout=salida)
        return ejecutar
    with wsl_simulado(montaje):
        assert autoingesta.perfil_windows({}, ejecutar=corre(error=subprocess.TimeoutExpired("cmd", 10))) is None
        assert autoingesta.perfil_windows({}, ejecutar=corre(b"%USERPROFILE%\r\n")) is None
        assert autoingesta.perfil_windows({}, ejecutar=corre(b"")) is None
        acentos = montaje / "c" / "Users" / "José"
        acentos.mkdir()
        assert autoingesta.perfil_windows({}, ejecutar=corre("C:\\Users\\José\r\n".encode("cp850"))) == acentos


@con_entorno
def test_activar_windows_con_claude_config_dir(base: Path) -> None:
    montaje, perfil = perfil_simulado(base)
    exe = perfil / ".local" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    config_dir = montaje / "d" / "ConfigClaude"
    (config_dir / "projects").mkdir(parents=True)
    usuario = "C:\\Users\\" + USUARIO_FICTICIO
    cmd_simulado(montaje, {"USERPROFILE": usuario, "CLAUDE_CONFIG_DIR": "D:\\ConfigClaude"})
    env = {"HOME": str(base / "home"), "WSL_DISTRO_NAME": "Ubuntu", "PATH": "/usr/bin"}
    entorno = Entorno(perfil, crear_config=False)
    with wsl_simulado(montaje):
        datos = autoingesta.activar(entorno.vault, environ=env, wsl=True, windows=True)
    config = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    proyectos = [str(perfil / ".claude" / "projects"), str(config_dir / "projects")]
    # Claude Code para Windows guarda las conversaciones en <CLAUDE_CONFIG_DIR>\\projects
    # y lee <CLAUDE_CONFIG_DIR>\\settings.json; el intermediario no reenvía la variable.
    assert config["transcript_roots"] == ["~/.claude/projects", *proyectos], config
    assert datos["raices_añadidas"] == proyectos, datos
    assert datos["settings_windows"] == "D:\\ConfigClaude\\settings.json", datos
    assert "D:\\ConfigClaude\\settings.json" in datos["siguiente_paso"], datos
    assert any("CLAUDE_CONFIG_DIR=D:\\ConfigClaude" in m for m in datos["mensajes"]), datos
    # claude.exe ve esa raíz como //d/... en las reglas de lectura del agente.
    assert autoingesta.reglas_raiz_windows(config_dir / "projects", montaje=str(montaje), distro="Ubuntu") == [
        "//d/ConfigClaude/projects"]
    # Una carpeta que no se ve desde WSL falla cerrado y no escribe nada.
    cmd_simulado(montaje, {"USERPROFILE": usuario, "CLAUDE_CONFIG_DIR": "E:\\NoMontada\\cfg"})
    otra = Entorno(perfil / "otra" if (perfil / "otra").mkdir() is None else perfil, crear_config=False)
    with wsl_simulado(montaje):
        try:
            autoingesta.activar(otra.vault, environ=env, wsl=True, windows=True)
        except AutoingestaError as exc:
            assert exc.code == "AGENT_WINDOWS_UNAVAILABLE" and "E:\\NoMontada\\cfg" in str(exc), exc
        else:
            raise AssertionError("se esperaba AGENT_WINDOWS_UNAVAILABLE")
    assert not otra.spool.exists()
    # Sin la variable (cmd.exe repite %CLAUDE_CONFIG_DIR%), solo el perfil.
    def corre(salida: bytes = b"", error: Exception | None = None):
        def ejecutar(*a, **k):
            assert a[0][1:] == ["/d", "/u", "/c", "echo", "%CLAUDE_CONFIG_DIR%"], a
            if error is not None:
                raise error
            return subprocess.CompletedProcess(a, 0, stdout=salida)
        return ejecutar
    with wsl_simulado(montaje):
        assert autoingesta.config_claude_windows({}, ejecutar=corre("%CLAUDE_CONFIG_DIR%\r\n".encode("utf-16-le"))) is None
        assert autoingesta.config_claude_windows({}, ejecutar=corre(b"%claude_config_dir%\r\n")) is None
        assert autoingesta.config_claude_windows({}, ejecutar=corre("D:\\ConfigClaude\r\n".encode("utf-16-le"))) == (
            config_dir, "D:\\ConfigClaude")
        # Si no se puede saber, no se supone que no existe: las conversaciones se perderían.
        for ejecutar in (corre(error=subprocess.TimeoutExpired("cmd", 10)), corre(b"")):
            try:
                autoingesta.config_claude_windows({}, ejecutar=ejecutar)
            except AutoingestaError as exc:
                assert exc.code == "AGENT_WINDOWS_UNAVAILABLE", exc
            else:
                raise AssertionError("se esperaba AGENT_WINDOWS_UNAVAILABLE")


@con_entorno
def test_exclusiones_con_rutas_de_windows(base: Path) -> None:
    montaje, perfil = perfil_simulado(base)
    entorno = Entorno(perfil)
    confidencial = perfil / "clientes" / "confidencial"
    confidencial.mkdir(parents=True)
    entorno.escribir(conversacion(3))
    cwd_w = "C:\\Users\\" + USUARIO_FICTICIO + "\\clientes\\confidencial"
    env = entorno.env(WSL_DISTRO_NAME="Ubuntu")
    patrones = ["~/clientes/confidencial", "~\\clientes\\confidencial",
                "C:\\Users\\" + USUARIO_FICTICIO + "\\Clientes\\CONFIDENCIAL",
                "c:/users/" + USUARIO_FICTICIO + "/clientes/*"]
    with wsl_simulado(montaje):
        for patron in patrones:
            valores = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
            valores["proyectos_excluidos"] = [patron]
            escribir_json_atomico(entorno.spool, "config.json", valores)
            resultado = capturar_transcripcion(entorno.vault, entorno.transcripcion, "sesion-1", "manual", cwd_w, env)
            assert resultado == {"estado": "excluida", "motivo": "proyecto"}, (patron, resultado)
        # El archivo .segundo-cerebro-ignorar se busca hasta el perfil de Windows (no hasta el HOME de WSL).
        valores["proyectos_excluidos"] = []
        escribir_json_atomico(entorno.spool, "config.json", valores)
        (perfil / ".segundo-cerebro-ignorar").write_text("", encoding="utf-8")
        resultado = capturar_transcripcion(entorno.vault, entorno.transcripcion, "sesion-1", "manual", cwd_w, env)
        assert resultado == {"estado": "excluida", "motivo": "archivo"}, resultado
        (perfil / ".segundo-cerebro-ignorar").unlink()
        (perfil.parent / ".segundo-cerebro-ignorar").write_text("", encoding="utf-8")
        resultado = capturar_transcripcion(entorno.vault, entorno.transcripcion, "sesion-1", "manual", cwd_w, env)
        assert resultado["estado"] == "capturado", resultado
    assert rutas_windows.perfil_de_ruta(str(montaje) + "/c/Users/Public/x", montaje=str(montaje)) is None
    assert rutas_windows.perfil_de_ruta(CASA + "/x/y", montaje=str(montaje)) is None


@con_entorno
def test_raices_de_transcripcion_en_forma_de_windows(base: Path) -> None:
    montaje, perfil = perfil_simulado(base)
    config = config_por_defecto()
    config["transcript_roots"] = ["C:\\Users\\" + USUARIO_FICTICIO + "\\.claude\\projects"]
    env = {"HOME": str(base), "CLAUDE_CONFIG_DIR": "C:\\Users\\" + USUARIO_FICTICIO + "\\otra-config"}
    with wsl_simulado(montaje):
        raices = autoingesta.raices_transcripcion(config, env)
    assert raices == [perfil / ".claude" / "projects", perfil / "otra-config" / "projects"], raices


@con_entorno
def test_content_file_limitado_en_la_autoingesta(base: Path) -> None:
    from claude_obsidian.autoingesta_politica import comprobar_origenes
    from claude_obsidian.transaction import TransactionValidationError
    from claude_obsidian.workflow import apply_workflow

    montaje, perfil = perfil_simulado(base)
    entorno = Entorno(perfil, crear_config=False)
    autoingesta.activar(entorno.vault)
    trabajo = perfil / "AppData" / "Local" / "Temp" / "claude-obsidian-autoingesta-x"
    trabajo.mkdir()
    (trabajo / "borrador.md").write_text("x", encoding="utf-8")
    procesando = entorno.spool / "procesando" / ("a" * 24 + ".md")
    procesando.write_text("x", encoding="utf-8")
    transcripcion = perfil / ".claude" / "projects" / "otro" / "s.jsonl"
    transcripcion.parent.mkdir(parents=True)
    transcripcion.write_text("{}", encoding="utf-8")
    usuario = "C:/Users/" + USUARIO_FICTICIO
    validos = ["borrador.md", str(trabajo / "borrador.md"),
               usuario + "/vault/.vault-meta/autoingesta/procesando/" + "a" * 24 + ".md"]
    invalidos = [usuario + "/.claude/projects/otro/s.jsonl",
                 "\\\\wsl$\\Ubuntu" + str(transcripcion).replace("/", "\\"),
                 "../../../../.claude/projects/otro/s.jsonl", str(transcripcion),
                 str(entorno.vault / "wiki" / "x.md")]
    previa = os.environ.get("WSL_DISTRO_NAME")
    os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
    try:
        _comprobar_content_file(entorno, trabajo, montaje, validos, invalidos, usuario)
    finally:
        if previa is None:
            os.environ.pop("WSL_DISTRO_NAME", None)
        else:
            os.environ["WSL_DISTRO_NAME"] = previa
    # Una ruta de Windows que no se puede traducir se toma como relativa al
    # paquete: no sale de él (y ese archivo no existe).
    comprobar_origenes(entorno.vault, {"writes": [{"path": "wiki/x.md", "content_file": "D:\\x\\y.md"}]}, trabajo)


def _comprobar_content_file(entorno, trabajo, montaje, validos, invalidos, usuario) -> None:
    from claude_obsidian.autoingesta_politica import comprobar_origenes
    from claude_obsidian.transaction import TransactionValidationError
    from claude_obsidian.workflow import apply_workflow

    with wsl_simulado(montaje):
        for valor in validos:
            comprobar_origenes(entorno.vault, {"writes": [{"path": "wiki/x.md", "content_file": valor}]}, trabajo)
        for valor in invalidos:
            try:
                comprobar_origenes(entorno.vault, {"writes": [{"path": "wiki/x.md", "content_file": valor}]}, trabajo)
            except TransactionValidationError as exc:
                assert exc.code == "CONTENT_FILE_NOT_ALLOWED", (valor, exc)
            else:
                raise AssertionError(("se esperaba CONTENT_FILE_NOT_ALLOWED", valor))
        # workflow apply --policy lo comprueba antes de leer nada.
        paquete = trabajo / "paquete.json"
        paquete.write_text(json.dumps({
            "schema": "claude-obsidian.transaction.v1", "operation_id": "autoingesta-" + "a" * 24,
            "operation_type": "ingest", "expected_hashes": {".raw/x.md": None},
            "writes": [{"path": ".raw/x.md", "mode": "create", "content_file": usuario + "/.claude/projects/otro/s.jsonl",
                        "sha256": "0" * 64}],
        }), encoding="utf-8")
        try:
            apply_workflow(entorno.vault, paquete, policy_path=entorno.spool / "politica.json")
        except TransactionValidationError as exc:
            assert exc.code == "CONTENT_FILE_NOT_ALLOWED", exc
        else:
            raise AssertionError("se esperaba CONTENT_FILE_NOT_ALLOWED")


@con_entorno
def test_sesion_del_propio_ejecutor_no_se_captura(base: Path) -> None:
    entorno = Entorno(base)
    entorno.escribir(conversacion(3))
    trabajo = base / "Temp" / (autoingesta.PREFIJO_TRABAJO + "abc123")
    trabajo.mkdir(parents=True)
    assert entorno.capturar(cwd=trabajo) == {"estado": "excluida", "motivo": "ejecutor"}
    assert entorno.pendientes() == []
    assert entorno.capturar()["estado"] == "capturado"


@con_entorno
def test_cli_activar_con_raiz_de_transcripciones(base: Path) -> None:
    entorno = Entorno(base, crear_config=False)
    extra = base / "otras-transcripciones"
    salida = _cli(entorno, "autoingesta", "activar", "--vault", str(entorno.vault),
                  "--raiz-transcripciones", str(extra), "--raiz-transcripciones", str(extra))
    assert salida.returncode == 0, salida.stderr
    datos = json.loads(salida.stdout)
    assert datos["raices_añadidas"] == [str(extra)] and "wsl" not in datos
    assert cargar_config(entorno.vault)["transcript_roots"] == ["~/.claude/projects", str(extra)]


# ---------------------------------------------------------------------------
# Regresiones de la segunda revisión de la rama de Windows


def _excluir(entorno: Entorno, *patrones: str) -> None:
    valores = json.loads((entorno.spool / "config.json").read_text(encoding="utf-8"))
    valores["proyectos_excluidos"] = list(patrones)
    escribir_json_atomico(entorno.spool, "config.json", valores)


def _meta_pendiente(entorno: Entorno, identificador: str) -> dict:
    return json.loads((entorno.spool / "pendiente" / (identificador + ".json")).read_text(encoding="utf-8"))


@con_entorno
def test_hook_de_windows_excluye_proyectos_fuera_del_perfil(base: Path) -> None:
    # El hook traducía el cwd antes de que la captura reconociera la sesión de
    # Windows: con un proyecto en D:\ (fuera de C:\Users\<usuario>), los
    # patrones en forma de Windows y sin mayúsculas no se aplicaban.
    montaje, perfil = perfil_simulado(base)
    for carpeta in ("Confidencial", "Abierto"):
        (montaje / "d" / "Trabajo" / carpeta).mkdir(parents=True)
    entorno = Entorno(perfil)
    entorno.escribir(conversacion(3))
    transcripcion_w = "C:\\" + str(entorno.transcripcion.relative_to(montaje / "c")).replace("/", "\\")
    env = entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA="1", WSL_DISTRO_NAME="Ubuntu")

    def hook(cwd_w, session_id: str, transcripcion: str = transcripcion_w) -> None:
        datos = {"session_id": session_id, "transcript_path": transcripcion, "hook_event_name": "PreCompact"}
        if cwd_w is not None:
            datos["cwd"] = cwd_w
        assert capturar_desde_hook(io.BytesIO(json.dumps(datos).encode("utf-8")), env) == 0

    with wsl_simulado(montaje):
        for numero, patron in enumerate(("D:\\Trabajo\\Confidencial", "d:/trabajo/confidencial", "CONFIDENCIAL",
                                         "D:\\Trabajo\\Conf*")):
            _excluir(entorno, patron)
            hook("D:\\Trabajo\\Confidencial", f"excluida-{numero}")
            assert entorno.pendientes() == [], patron
        # Un proyecto no excluido en D:\ se captura con el nombre de su carpeta.
        _excluir(entorno, "D:\\Trabajo\\Confidencial")
        hook("D:\\Trabajo\\Abierto", "abierto")
        (identificador,) = entorno.pendientes()
        assert _meta_pendiente(entorno, identificador)["proyecto"] == "Abierto"
        # Por la vía del hook, "~" también es el perfil de Windows.
        (perfil / "clientes" / "secreto").mkdir(parents=True)
        _excluir(entorno, "~\\clientes\\secreto")
        hook("C:\\Users\\" + USUARIO_FICTICIO + "\\clientes\\secreto", "perfil")
        assert entorno.pendientes() == [identificador]

        # Sin cwd en la entrada, el de la transcripción (en forma de Windows) se
        # traduce: exclusión por nombre y nombre del proyecto correctos.
        sin_cwd = entorno.proyectos / "sin-cwd.jsonl"
        cwd_meta = "C:\\Users\\" + USUARIO_FICTICIO + "\\clientes\\secreto"
        sin_cwd.write_bytes(jsonl([dict(e, cwd=cwd_meta) for e in conversacion(3)]))
        sin_cwd_w = "C:\\" + str(sin_cwd.relative_to(montaje / "c")).replace("/", "\\")
        _excluir(entorno, "secreto")
        hook(None, "sin-cwd", sin_cwd_w)
        assert entorno.pendientes() == [identificador]
        resultado = capturar_transcripcion(entorno.vault, sin_cwd, "sin-cwd-manual", "manual", None, env)
        assert resultado == {"estado": "excluida", "motivo": "proyecto"}, resultado
        _excluir(entorno)
        resultado = capturar_transcripcion(entorno.vault, sin_cwd, "sin-cwd-manual", "manual", None, env)
        assert resultado["estado"] == "capturado", resultado
        assert _meta_pendiente(entorno, resultado["id"])["proyecto"] == "secreto"

        # La recaptura guarda las rutas originales: al repetirse, la sesión
        # sigue reconociéndose como de Windows.
        bloqueo = entorno.spool / "capturar.lock"
        bloqueo.mkdir()
        escribir_json_atomico(bloqueo, "owner.json",
                              {"pid": os.getpid(), "host": socket.gethostname(), "started_epoch": time.time()})
        original = autoingesta.ESPERA_BLOQUEO_CAPTURA
        autoingesta.ESPERA_BLOQUEO_CAPTURA = 0.1
        try:
            hook("D:\\Trabajo\\Confidencial", "aplazada")
        finally:
            autoingesta.ESPERA_BLOQUEO_CAPTURA = original
        (marca,) = list((entorno.spool / "recaptura").glob("*.json"))
        datos = json.loads(marca.read_text(encoding="utf-8"))
        assert datos["cwd"] == "D:\\Trabajo\\Confidencial" and datos["transcript_path"] == transcripcion_w, datos
        autoingesta.eliminar_bloqueo(bloqueo)
        _excluir(entorno, "confidencial")
        resultados = autoingesta.procesar_recapturas(entorno.vault, entorno.spool, env)
        assert resultados == [{"estado": "excluida", "motivo": "proyecto"}], resultados


@con_entorno
def test_cwd_de_windows_sin_equivalente_en_wsl_no_se_captura(base: Path) -> None:
    # Una carpeta de red, otra distribución o una unidad sin montar no permiten
    # buscar .segundo-cerebro-ignorar: la sesión no se captura (falla cerrado).
    montaje, perfil = perfil_simulado(base)
    entorno = Entorno(perfil)
    entorno.escribir(conversacion(3))
    env = entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA="1", WSL_DISTRO_NAME="Ubuntu")
    with wsl_simulado(montaje):
        for numero, cwd_w in enumerate(("\\\\servidor\\compartido\\clientes\\secreto",
                                        "\\\\wsl.localhost\\OtraDistro\\srv\\proyecto",
                                        "E:\\sin\\montar")):
            resultado = capturar_transcripcion(entorno.vault, entorno.transcripcion, f"s{numero}", "manual", cwd_w, env)
            assert resultado == {"estado": "excluida", "motivo": "ruta_sin_equivalente"}, (cwd_w, resultado)
        assert entorno.pendientes() == []
        registro = (entorno.spool / "ejecutor.log").read_text(encoding="utf-8")
        assert registro.count("sin equivalente en WSL") == 3, registro
        # La misma distribución sí tiene equivalente y se captura.
        propia = "\\\\wsl.localhost\\Ubuntu" + str(entorno.cwd).replace("/", "\\")
        resultado = capturar_transcripcion(entorno.vault, entorno.transcripcion, "propia", "manual", propia, env)
        assert resultado["estado"] == "capturado", resultado
    assert rutas_windows.es_ruta_windows("C:\\x") and rutas_windows.es_ruta_windows("c:/x")
    assert rutas_windows.es_ruta_windows("\\\\srv\\r") and rutas_windows.es_ruta_windows("//wsl$/Ubuntu/x")
    assert not rutas_windows.es_ruta_windows(CASA + "/ana") and not rutas_windows.es_ruta_windows("")
    assert not rutas_windows.es_ruta_windows(None) and not rutas_windows.es_ruta_windows("relativa\\x")


@con_entorno
def test_captura_manual_con_rutas_traducidas_por_el_intermediario(base: Path) -> None:
    # autoingesta capturar desde Windows: el intermediario traduce --transcripcion
    # y --cwd (C:\\... → /mnt/c/..., E:\\x → /mnt/e/x aunque E: no esté montada).
    # La sesión se reconoce como de Windows por la transcripción, en un disco
    # de Windows, aunque el proyecto esté fuera del perfil.
    montaje, perfil = perfil_simulado(base)
    confidencial = montaje / "d" / "Trabajo" / "Confidencial"
    confidencial.mkdir(parents=True)
    entorno = Entorno(perfil)
    entorno.escribir(conversacion(3))
    env = entorno.env(CLAUDE_OBSIDIAN_AUTOINGESTA="1", WSL_DISTRO_NAME="Ubuntu")

    def capturar(cwd: str, session_id: str, entorno_captura: dict = env) -> dict:
        return capturar_transcripcion(entorno.vault, entorno.transcripcion, session_id, "manual", cwd, entorno_captura)

    with wsl_simulado(montaje):
        for numero, patron in enumerate(("D:\\Trabajo\\Conf*", "CONFIDENCIAL", "d:/trabajo/confidencial")):
            _excluir(entorno, patron)
            assert capturar(str(confidencial), f"d-{numero}") == {"estado": "excluida", "motivo": "proyecto"}, patron
        _excluir(entorno)
        # Unidad sin montar, ya traducida: no se puede comprobar .segundo-cerebro-ignorar.
        resultado = capturar(str(montaje / "e" / "sin" / "montar"), "sin-montar")
        assert resultado == {"estado": "excluida", "motivo": "ruta_sin_equivalente"}, resultado
        # Una carpeta que ya no existe en una unidad montada sí se captura: los
        # .segundo-cerebro-ignorar de las carpetas superiores siguen ahí.
        (perfil / "clientes").mkdir()
        (perfil / "clientes" / ".segundo-cerebro-ignorar").write_bytes(b"")
        resultado = capturar(str(perfil / "clientes" / "borrada"), "borrada-excluida")
        assert resultado == {"estado": "excluida", "motivo": "archivo"}, resultado
        resultado = capturar(str(montaje / "c" / "borrada"), "borrada")
        assert resultado["estado"] == "capturado", resultado
        assert entorno.pendientes() == [resultado["id"]]

        # Proyecto de Windows abierto dentro de Ubuntu (\\wsl.localhost\\Ubuntu\\home\\...):
        # "~" es la carpeta personal de Ubuntu, no el perfil de Windows de la
        # transcripción.
        casa_linux = base / "casa-linux"
        secreto = casa_linux / "clientes" / "secreto"
        secreto.mkdir(parents=True)
        env_linux = dict(env, HOME=str(casa_linux))
        unc = "\\\\wsl.localhost\\Ubuntu" + str(secreto).replace("/", "\\")
        _excluir(entorno, "~/clientes/secreto")
        resultado = capturar(unc, "unc", env_linux)
        assert resultado == {"estado": "excluida", "motivo": "proyecto"}, resultado
        _excluir(entorno)
        (casa_linux / "clientes" / ".segundo-cerebro-ignorar").write_bytes(b"")
        resultado = capturar(unc, "unc-archivo", env_linux)
        assert resultado == {"estado": "excluida", "motivo": "archivo"}, resultado
    assert rutas_windows.unidad_de_ruta(str(montaje / "e" / "x"), montaje=str(montaje)) == str(montaje / "e")
    assert rutas_windows.unidad_de_ruta(str(montaje / "e"), montaje=str(montaje)) == str(montaje / "e")
    assert rutas_windows.unidad_de_ruta(str(montaje / "wsl" / "x"), montaje=str(montaje)) is None
    assert rutas_windows.unidad_de_ruta(CASA + "/ana", montaje=str(montaje)) is None


@con_entorno
def test_linea_resultado_deja_la_sesion_en_ok(base: Path) -> None:
    # Con código 0 y una línea RESULTADO de error, sesion_agente.json quedaba en
    # sin_sesion y el hook Stop seguía pidiendo claude auth login.
    entorno = EntornoEjecutor(base)
    entorno.escribir(conversacion(2))
    identificador = entorno.capturar()["id"]
    autoingesta.guardar_sesion_agente(entorno.spool, autoingesta.SESION_SIN, windows=False)
    assert autoingesta.estado(entorno.vault)["sesion_agente"] == "sin_sesion"
    resultado = entorno.ejecutar(modo="error_cero")
    assert resultado["procesados"] == [{"id": identificador, "estado": "pendiente"}], resultado
    meta = entorno.meta("pendiente", identificador)
    assert meta["ultimo_error"] == "WORKFLOW_INCOMPLETE" and meta["intentos"] == 1, meta
    estado = autoingesta.estado(entorno.vault)
    assert estado["sesion_agente"] == "ok" and "sesion_agente_mensaje" not in estado, estado
    # La línea RESULTADO basta: no hace falta consultar auth status.
    assert entorno.llamadas_auth() == []


def test_envoltorio_no_aborta_si_taskkill_escribe_en_stderr() -> None:
    # Con $ErrorActionPreference = 'Stop', Windows PowerShell 5.1 convierte el
    # stderr de un programa redirigido con 2>&1 en un error terminante.
    script = autoingesta.ENVOLTORIO_WINDOWS
    assert script.startswith("$ErrorActionPreference = 'Stop'")
    lanzado = script.index("$proceso = [System.Diagnostics.Process]::Start($psi)")
    continuar = script.index("$ErrorActionPreference = 'Continue'")
    taskkill = script.index("& $taskkill")
    assert lanzado < continuar < taskkill
    (linea_taskkill,) = [l.strip() for l in script.splitlines() if "& $taskkill" in l]
    assert linea_taskkill.startswith("try {") and linea_taskkill.endswith("catch { }"), linea_taskkill
    assert script.index("$codigo = 124") > taskkill and script.rstrip().endswith("exit $codigo")


@con_entorno
def test_perfil_de_windows_en_utf16(base: Path) -> None:
    # cmd.exe /u escribe en UTF-16LE: también sirven perfiles fuera de cp850.
    montaje, _perfil = perfil_simulado(base)
    llamadas: list = []

    def corre(salida: bytes):
        def ejecutar(argumentos, **_k):
            llamadas.append(list(argumentos))
            return subprocess.CompletedProcess(argumentos, 0, stdout=salida)
        return ejecutar

    with wsl_simulado(montaje):
        for nombre in ("Иван", "山田", "José"):
            carpeta = montaje / "c" / "Users" / nombre
            carpeta.mkdir()
            salida = ("C:\\Users\\" + nombre + "\r\n").encode("utf-16-le")
            assert autoingesta.perfil_windows({}, ejecutar=corre(salida)) == carpeta, nombre
        assert all(a[1:] == ["/d", "/u", "/c", "echo", "%USERPROFILE%"] for a in llamadas), llamadas
        # Sin UTF-16 (por ejemplo, si /u no se respetara) siguen valiendo las páginas de consola.
        assert autoingesta.perfil_windows({}, ejecutar=corre("C:\\Users\\José\r\n".encode("cp850"))) == carpeta
        assert autoingesta.perfil_windows({}, ejecutar=corre("%USERPROFILE%\r\n".encode("utf-16-le"))) is None


def _espera_ruta_no_admitida(funcion, *args, **kwargs) -> AutoingestaError:
    try:
        funcion(*args, **kwargs)
    except AutoingestaError as exc:
        assert exc.code == "AGENT_PATH_NOT_SUPPORTED", exc.code
        return exc
    raise AssertionError("se esperaba AGENT_PATH_NOT_SUPPORTED")


@con_entorno
def test_rutas_que_no_caben_en_las_reglas_del_agente(base: Path) -> None:
    # --allowedTools se separa en comas y espacios fuera de paréntesis, sin
    # contar niveles: un ")" seguido de un espacio parte la regla.
    partir = autoingesta.partir_reglas
    assert partir('Read,Grep Bash(python3 "/a b/c.py" workflow apply:*),Edit(/x/Obsidian (iCloud)/**)') == [
        "Read", "Grep", 'Bash(python3 "/a b/c.py" workflow apply:*)', "Edit(/x/Obsidian (iCloud)/**)"]
    assert partir('Bash(python3 "D:/Perfiles/Ana (Trabajo)/c.py" workflow inspect:*)') == [
        'Bash(python3 "D:/Perfiles/Ana (Trabajo)/c.py"', "workflow", "inspect:*)"]
    comprobar = autoingesta.comprobar_regla
    # Se admiten: espacios, tildes y un paréntesis que no va seguido de un espacio.
    comprobar("Edit(//d/Notas/Obsidian (iCloud)/**)", "D:/Notas/Obsidian (iCloud)", "la bóveda", patron=True)
    comprobar('Bash(python3 "/opt/Mi bóveda/c.py" workflow apply:*)', "/opt/Mi bóveda/c.py", "la CLI", patron=False)
    for regla, ruta, patron in (
        ('Bash(python3 "D:/Perfiles/Ana (Trabajo)/c.py" workflow inspect:*)', "D:/Perfiles/Ana (Trabajo)/c.py", False),
        ("Edit(//d/Notas (2024)/Mi bóveda/**)", "D:/Notas (2024)/Mi bóveda", True),
        ("Edit(//d/Notas/a), b/**)", "D:/Notas/a), b", True),
        ("Edit(//d/Notas/[2024] Notas/**)", "D:/Notas/[2024] Notas", True),
        ("Read(/x/y*z/**)", "/x/y*z", True),
        ('Bash(python3 "/x/"y"/c.py" workflow apply:*)', '/x/"y"/c.py', False),
        # En macOS y Linux "\\" es parte del nombre; la regla lo leería como "/".
        ("Edit(//x/a\\b/**)", "/x/a\\b", True),
        # La sintaxis de gitignore descarta los espacios finales: la regla
        # nombraría "/x/Notas" en lugar de "/x/Notas ".
        ("Edit(//x/Notas /**)", "/x/Notas ", True),
        ("Read(//x/Notas \t/**)", "/x/Notas \t/", True),
    ):
        exc = _espera_ruta_no_admitida(comprobar, regla, ruta, "la ruta", patron=patron)
        assert ruta in str(exc), str(exc)
    exc = _espera_ruta_no_admitida(comprobar, 'Bash(python3 "D:/A (B)/c.py" workflow apply:*)', "D:/A (B)/c.py",
                                   "la CLI", patron=False)
    assert "--allowedTools o --disallowedTools" in str(exc), str(exc)
    # Un espacio dentro de la ruta, o una barra invertida en una regla Bash, sí caben.
    comprobar("Edit(//x/Notas /Mi bóveda/**)", "/x/Notas /Mi bóveda", "la bóveda", patron=True)
    comprobar('Bash(python3 "/x/a\\b/c.py" workflow apply:*)', "/x/a\\b/c.py", "la CLI", patron=False)
    # Las reglas del agente de macOS y Linux aplican la misma comprobación.
    assert "Edit(//x/Obsidian (iCloud)/**)" in autoingesta.herramientas_prohibidas(Path("/x/Obsidian (iCloud)"), [])
    _espera_ruta_no_admitida(autoingesta.herramientas_prohibidas, Path("/x/Notas (2024)/Mi bóveda"), [])
    _espera_ruta_no_admitida(autoingesta.herramientas_prohibidas, Path("/x/v"), [Path("/x/[r]")])
    _espera_ruta_no_admitida(autoingesta.herramientas_agente, "python3", Path("/tmp/a (b) c"))

    # activar lo comprueba antes de escribir nada.
    raro = base / "Notas [2024]"
    raro.mkdir()
    entorno = Entorno(raro, crear_config=False)
    exc = _espera_ruta_no_admitida(autoingesta.activar, entorno.vault, environ=entorno.env())
    assert "la ruta de la bóveda" in str(exc), str(exc)
    assert not entorno.spool.exists()

    # En modo Windows, un perfil con ")" parte la regla Bash de la CLI (tras la
    # ruta siempre va un espacio), aunque las reglas Read y Edit lo admitan.
    (base / "mnt" / "c").mkdir(parents=True)
    montaje = (base / "mnt").resolve()
    perfil = montaje / "c" / "Users" / "Ana (Trabajo)"
    temporal = perfil / "AppData" / "Local" / "Temp"
    temporal.mkdir(parents=True)
    exe = perfil / ".local" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    cli = cli_simulada(perfil)
    windows = Entorno(perfil, config={"agente": {"comando": [str(exe), "-p"], "argumentos_extra": [],
                                                  "timeout_segundos": 60}})
    windows.escribir(conversacion(2))
    identificador = windows.capturar()["id"]
    config = cargar_config(windows.vault)
    base_auto = windows.spool.resolve()
    meta = autoingesta.mover_elemento(base_auto, identificador, "pendiente", "procesando")
    trabajo = Path(tempfile.mkdtemp(prefix="claude-obsidian-autoingesta-", dir=str(temporal))).resolve()
    with wsl_simulado(montaje):
        exc = _espera_ruta_no_admitida(
            autoingesta.plan_agente, config, raiz=windows.vault.resolve(), base=base_auto, metadatos=meta,
            operation_id="autoingesta-" + identificador, politica_sha="0" * 64, trabajo=trabajo,
            environ={"PATH": "/usr/bin", "HOME": str(windows.home), "WSL_DISTRO_NAME": "Ubuntu"},
            windows=True, cli=cli, powershell="/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        )
    assert "Ana (Trabajo)" in str(exc) and "CLI" in str(exc), str(exc)
    assert not (trabajo / autoingesta.ARCHIVO_ENVOLTORIO).exists()


PRUEBAS = [
    test_normalizacion_claude_code,
    test_render_es_determinista_y_recorta,
    test_redaccion,
    test_captura_basica_y_metadatos,
    test_incremental_sin_turnos_repetidos,
    test_prefiltro_acumula_con_la_parte_siguiente,
    test_idempotencia,
    test_exclusion_por_frase_es_permanente,
    test_exclusion_por_archivo_y_proyecto,
    test_confinamiento_de_transcripcion,
    test_spool_enlazado_falla_cerrado,
    test_config_invalida,
    test_hook_en_proceso,
    test_hook_lanza_ejecutor_desacoplado,
    test_hook_por_script,
    test_hook_sin_configuracion_no_escribe,
    test_hook_registra_errores_sin_salida,
    test_mover_elemento_entre_estados,
    test_modulo_de_captura_no_importa_el_motor,
    test_ejecutor_aplica_con_agente_falso,
    test_ejecutor_reintenta_y_falla,
    test_ejecutor_tiempo_agotado,
    test_ejecutor_rechazo_de_politica_va_a_revision,
    test_ejecutor_bloqueo_recuperacion_y_espera,
    test_ejecutor_por_lotes,
    test_interprete_del_ejecutor_requiere_python_311,
    test_cli_autoingesta,
    test_cli_activar_crea_archivos_y_doctor_silencioso,
    test_cli_hook_capture_session_equivale_a_la_via_rapida,
    test_bloqueo_obsoleto_irrecuperable_no_gira,
    test_recuperar_bloqueo_no_borra_uno_nuevo,
    test_incremental_no_pierde_texto_fusionado,
    test_conversacion_demasiado_grande_avanza,
    test_exclusion_descarta_partes_anteriores,
    test_clasificacion_por_linea_resultado,
    test_cita_de_policy_rejected_no_va_a_revision,
    test_elemento_invalido_no_bloquea_la_cola,
    test_reintento_tras_rollback_usa_sufijo,
    test_hook_exige_la_boveda_por_entorno,
    test_comando_del_agente_restringido,
    test_entorno_minimo_del_agente,
    test_agente_que_modifica_la_configuracion,
    test_captura_ocupada_queda_aplazada,
    test_activar_excluye_conversaciones_de_git,
    test_redaccion_formatos_adicionales,
    test_rutas_windows_ida_y_vuelta,
    test_citas_de_windows_y_decodificacion,
    test_hook_con_rutas_de_windows_en_wsl,
    test_motor_lee_content_file_y_politica_en_forma_de_windows,
    test_plan_del_agente_en_modo_windows,
    test_ejecutor_en_modo_windows_de_punta_a_punta,
    test_lanzamiento_del_ejecutor_en_wsl,
    test_hook_en_wsl_lanza_desde_windows,
    test_activar_en_wsl_anade_raiz_y_agente,
    test_activar_windows_con_claude_config_dir,
    test_detalles_del_envoltorio_y_del_log_en_windows,
    test_paquete_del_ayudante_de_la_e2e_de_windows_pasa_la_politica,
    test_cli_activar_con_raiz_de_transcripciones,
    test_sesion_del_propio_ejecutor_no_se_captura,
    test_coherencia_de_agente_windows,
    test_respaldo_termina_claude_exe_por_operation_id,
    test_ejecutor_sin_sesion_no_gasta_intentos_y_detiene_el_lote,
    test_ejecutor_sesion_vencida_y_fallo_con_sesion,
    test_interpretar_auth_status,
    test_sin_sesion_en_modo_windows_usa_el_envoltorio,
    test_exclusiones_con_rutas_de_windows,
    test_raices_de_transcripcion_en_forma_de_windows,
    test_content_file_limitado_en_la_autoingesta,
    test_hook_de_windows_excluye_proyectos_fuera_del_perfil,
    test_cwd_de_windows_sin_equivalente_en_wsl_no_se_captura,
    test_captura_manual_con_rutas_traducidas_por_el_intermediario,
    test_linea_resultado_deja_la_sesion_en_ok,
    test_envoltorio_no_aborta_si_taskkill_escribe_en_stderr,
    test_perfil_de_windows_en_utf16,
    test_rutas_que_no_caben_en_las_reglas_del_agente,
]


def main() -> None:
    for prueba in PRUEBAS:
        prueba()
    print("All autoingesta tests passed.")


if __name__ == "__main__":
    main()
