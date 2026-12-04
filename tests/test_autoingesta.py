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

prompt = next(a for a in sys.argv[1:] if a.startswith("Eres el ejecutor"))


def dato(nombre):
    return re.search(r"^- " + re.escape(nombre) + r": (.+)$", prompt, re.M).group(1).strip()


ajustes = json.loads((Path(sys.argv[0]).parent / "falso.json").read_text(encoding="utf-8"))
registro = ajustes.get("registro")
if registro:
    with open(registro, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "argv": sys.argv[1:],
            "ejecutor": os.environ.get("CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR"),
            "vault": os.environ.get("CLAUDE_OBSIDIAN_VAULT"),
            "cwd": os.getcwd(),
            "entorno": sorted(os.environ),
        }) + "\n")
modo = ajustes.get("modo", "ok")
if modo == "falla":
    print("algo salió mal")
    sys.exit(3)
if modo == "cita":
    print("Antes vi RESULTADO: POLICY_REJECTED en el ejemplo, pero falló otra cosa.")
    print("RESULTADO: WORKFLOW_INCOMPLETE")
    sys.exit(1)
if modo == "manipula":
    config = Path(dato("Bóveda")) / ".vault-meta" / "autoingesta" / "config.json"
    config.write_text(config.read_text(encoding="utf-8").replace('"enabled": true', '"enabled": true, "x": 1'), encoding="utf-8")
    print("RESULTADO: aplicado")
    sys.exit(0)

vault = Path(dato("Bóveda"))
spool = dato("Fuente")
operation_id = dato("operation_id")
destino = dato("Destino de la fuente")
politica = dato("Política")
trabajo = Path(dato("Directorio de trabajo"))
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

    def env_agente(self, **extra: str) -> dict:
        valores = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_OBSIDIAN_")}
        valores.update(self.env())
        valores.pop("CLAUDE_OBSIDIAN_VAULT", None)
        # El agente falso no es claude: solo se admite en modo de prueba.
        valores["CLAUDE_OBSIDIAN_AUTOINGESTA_AGENTE_PRUEBA"] = "1"
        valores.update(extra)
        return valores

    def ajustar(self, modo: str = "ok") -> None:
        (self.script.parent / "falso.json").write_text(
            json.dumps({"modo": modo, "registro": str(self.registro)}), encoding="utf-8"
        )

    def ejecutar(self, **extra: object) -> dict:
        self.ajustar(str(extra.pop("modo", "ok")))
        return autoingesta.ejecutar(self.vault, environ=self.env_agente(), **extra)

    def llamadas(self) -> list:
        if not self.registro.exists():
            return []
        return [json.loads(l) for l in self.registro.read_text(encoding="utf-8").splitlines()]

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
    assert doctor["autoingesta"] == {"enabled": True, "pendientes": 1, "fallidos": 0, "revision": 0}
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
]


def main() -> None:
    for prueba in PRUEBAS:
        prueba()
    print("All autoingesta tests passed.")


if __name__ == "__main__":
    main()
