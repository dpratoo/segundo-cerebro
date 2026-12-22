"""Contrato de Stop, WSL, agy por stdin y transacciones reales en bóvedas temporales."""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_autoingesta import argv_windows, perfil_simulado, wsl_simulado
from claude_obsidian import autoingesta as ai
from claude_obsidian.antigravity import HOSTS, NOMBRE_HOOK, RUTA_LOG
from claude_obsidian.rutas_windows import ruta_a_windows

SID = "ba1957f2-93b6-4cf5-aed0-308040278bf9"
DECISION = "Usaremos el calendario del equipo para las entregas"
NOTA = {"tipo": "concept", "titulo": "Calendario del equipo", "texto": DECISION, "evidencia": DECISION}


def usuario(texto):
    return {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
            "created_at": "2026-01-21T12:49:44Z",
            "content": "<USER_REQUEST>\n" + texto + "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>privado</ADDITIONAL_METADATA>"}


def respuesta(notas):
    return json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": {"notas": notas}}})


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        montaje, self.perfil = perfil_simulado(Path(tmp.name))
        wsl = wsl_simulado(montaje)
        wsl.__enter__()
        self.addCleanup(wsl.__exit__, None, None, None)
        self.vault = self.perfil / "Mi bóveda"
        shutil.copytree(ROOT / "templates/vault", self.vault)
        (self.vault / ".obsidian").mkdir(exist_ok=True)
        self.base = self.vault / ".vault-meta/autoingesta"
        self.proyecto = self.perfil / "Proyecto Ámbar"
        self.proyecto.mkdir()
        self.exe = self.perfil / "AppData/Local/agy/bin/agy.exe"
        for ruta in [self.exe, self.perfil / "AppData/Local/Programs/segundo-cerebro-puente/python3.exe",
                     montaje / ai.POWERSHELL_WSL]:
            ruta.parent.mkdir(parents=True, exist_ok=True)
            ruta.touch()
        self.env = {"WSL_DISTRO_NAME": "Ubuntu", "HOME": str(self.perfil), ai.ENV_LLAVE: "1",
                    ai.ENV_VAULT: str(self.vault)}
        self.hooks = self.perfil / ".gemini/config/hooks.json"
        self.hooks.parent.mkdir(parents=True)
        self.hooks.write_bytes(b'{"otro":{"Stop":[]}}')
        self.trans = self.perfil / ".gemini/antigravity-ide/brain" / SID / RUTA_LOG
        self.trans.parent.mkdir(parents=True)
        self.agregar(usuario(DECISION + ". " + "Detalle " * 25 + " token=secreto123"),
                     {"type": "EPHEMERAL_MESSAGE", "content": "privado"},
                     {"type": "PLANNER_RESPONSE", "status": "DONE", "source": "MODEL",
                      "content": "Anotado.", "thinking": "privado", "tool_calls": [{"name": "privado"}]},
                     {"type": "RUN_COMMAND", "source": "MODEL", "status": "DONE", "content": "privado"},
                     usuario("También sirve para coordinar reuniones y revisar prioridades."))
        self.evento = {"hookEventName": "Stop", "fullyIdle": True, "conversationId": SID,
                       "rootConversationId": SID, "transcriptPath": ruta_a_windows(self.trans),
                       "cwd": ruta_a_windows(self.proyecto), "workspacePaths": [ruta_a_windows(self.proyecto)]}
        self.activar()

    def activar(self, instalar=False):
        with patch.object(ai, "SCRIPT_CLI", self.perfil / "Mis programas/scripts/claude-obsidian.py"):
            return ai.activar(self.vault, proveedor="antigravity", windows=True, environ=self.env,
                              instalar_hook=instalar, ejecutar_automaticamente=False)

    def agregar(self, *pasos):
        with self.trans.open("a", encoding="utf-8") as archivo:
            for paso in pasos:
                archivo.write(json.dumps(paso, ensure_ascii=False) + "\n")

    def hook(self, **cambios):
        entrada = io.BytesIO(json.dumps({**self.evento, **cambios}).encode())
        self.assertEqual(ai.capturar_desde_hook(entrada, self.env), 0)

    def cola(self, estado=ai.PENDIENTE):
        return ai.listar_elementos(self.base, estado)

    def ejecutar(self, salida, codigo=0, esperado="hecho"):
        with patch.object(ai, "lanzar_agente", return_value=(codigo, salida)) as agente:
            informe = ai.ejecutar(self.vault, environ=self.env)
            self.assertEqual([p["estado"] for p in informe["procesados"]], [esperado],
                             (informe, (self.base / ai.ARCHIVO_LOG).read_text()))
            agente.assert_called_once()

    def test_instalacion_explicita_idempotente(self):
        original = self.hooks.read_bytes()
        self.assertEqual(original, b'{"otro":{"Stop":[]}}')
        informe = self.activar(True)
        self.assertEqual((self.hooks.parent / informe["hook"]["copia"]).read_bytes(), original)
        archivo = json.loads(self.hooks.read_bytes())
        self.assertIn("otro", archivo)
        comando = archivo[NOMBRE_HOOK]["Stop"][0]["command"]
        self.assertIn("python3.exe", comando)
        self.assertIn(ruta_a_windows(self.vault), comando)
        self.assertIn("hook capture-session", comando)
        self.assertFalse(self.activar(True)["hook"]["modificado"])
        self.assertEqual(len(informe["transcript_roots"]), len(HOSTS))
        self.assertNotIn(".claude", str(informe["transcript_roots"]))
        for invalido in [b'{', b'{"x":1,"x":2}', json.dumps({NOMBRE_HOOK: {}}).encode()]:
            self.hooks.write_bytes(invalido)
            with self.assertRaises(ai.AutoingestaError):
                self.activar(True)
            self.assertEqual(self.hooks.read_bytes(), invalido)

    def test_guardas(self):
        with self.assertRaisesRegex(ai.AutoingestaError, "otro proveedor"):
            ai.activar(self.vault)
        with self.assertRaisesRegex(ai.AutoingestaError, "WSL"):
            ai.activar(self.vault, proveedor="antigravity")
        with patch.dict(self.env, {ai.ENV_LLAVE: "0"}):
            self.hook()
        with patch.dict(self.env, {ai.ENV_EJECUTOR: "1"}):
            self.hook()
        self.hook(fullyIdle=False)
        self.hook(rootConversationId="subagente")
        self.hook(conversationId="otro", rootConversationId="otro")
        self.hook(transcriptPath=ruta_a_windows(self.vault / "wiki/hot.md"))
        self.hook(workspacePaths=["Z:\\fuera"])
        self.hook(hookEventName="SessionStart")
        otro = self.perfil / "otro"
        otro.mkdir()
        (otro / ".segundo-cerebro-ignorar").touch()
        self.hook(workspacePaths=[ruta_a_windows(self.proyecto), ruta_a_windows(otro)])
        self.assertEqual([], self.cola())
        ai.desactivar(self.vault)
        self.hook()
        self.assertEqual([], self.cola())

    def test_captura_incremental_y_exclusion(self):
        self.hook()
        self.hook()
        self.assertEqual(len(self.cola()), 1)
        texto = (self.base / "pendiente" / (self.cola()[0] + ".md")).read_text()
        for descartar in ("privado", "secreto123", "Claude Code", "USER_REQUEST", "ADDITIONAL_METADATA"):
            self.assertNotIn(descartar, texto)
        for conservar in ("Google Antigravity", DECISION, "Anotado.", "REDACTADO", "Proyecto Ámbar"):
            self.assertIn(conservar, texto)
        self.agregar(usuario("Tercer turno"))
        self.hook()
        nuevo, = self.cola()
        unida = (self.base / "pendiente" / (nuevo + ".md")).read_text()
        self.assertIn("Tercer turno", unida)
        self.assertEqual(unida.count(DECISION), 1)
        self.agregar(usuario("No guardes esta conversación"))
        self.hook()
        self.assertEqual([], self.cola())
        self.assertTrue(ai.sesion_excluida(self.base, SID))

    def test_plan_y_ejecucion(self):
        self.hook()
        ident, = self.cola()
        def agy(comando, *, cwd, **kwargs):
            datos = json.loads((cwd / ai.ARCHIVO_ENVOLTORIO).read_bytes())
            self.assertEqual(datos["exe"], ruta_a_windows(self.exe))
            self.assertEqual(datos["entorno"], {ai.ENV_EJECUTOR: "1"})
            self.assertNotIn(DECISION, datos["argumentos"])
            args = argv_windows(datos["argumentos"])
            self.assertIn("command(*)", json.loads(args[args.index("--settings")+1])["permissions"]["deny"])
            self.assertIn("notas", json.loads(args[args.index("--json-schema")+1])["properties"])
            self.assertIn(DECISION, json.loads(datos["entrada"])["message"]["content"])
            self.assertNotIn("secreto123", datos["entrada"])
            return 0, respuesta([NOTA])
        with patch.object(ai, "lanzar_agente", side_effect=agy):
            informe = ai.ejecutar(self.vault, environ=self.env)
        self.assertEqual(self.cola(ai.HECHO), [ident], (informe, (self.base / ai.ARCHIVO_LOG).read_text()))
        raw = self.vault / ".raw/conversaciones/antigravity"
        self.assertEqual(len(list(raw.glob("*.md"))), 1)
        ruta = self.vault / "wiki/concepts/calendario-del-equipo.md"
        primera = ruta.read_bytes()
        self.assertIn(DECISION, primera.decode())
        self.assertNotIn(DECISION, (self.base / ai.ARCHIVO_LOG).read_text())
        self.agregar(usuario(DECISION + " también en enero"))
        self.hook()
        self.ejecutar(respuesta([dict(NOTA, texto=DECISION + " también en enero")]))
        self.assertTrue(ruta.read_bytes().startswith(primera))
        self.assertEqual(len(list(raw.glob("*.md"))), 2)
        for registro, campo, clave, valor in [("source", "sources", "review_status", "unreviewed"),
                                              ("claim", "claims", "assessment", "provisional")]:
            datos = json.loads((self.vault / f"wiki/meta/ledgers/{registro}-ledger.json").read_bytes())
            self.assertEqual([r[clave] for r in datos[campo].values()], [valor, valor])
        self.hook()
        self.assertEqual([], self.cola())

    def test_sin_sesion_y_sin_notas(self):
        self.hook()
        self.ejecutar("Error: authentication required. Run 'agy' to log in, then retry.", 1, "sin_sesion")
        self.assertEqual(ai.leer_metadatos(self.base, ai.PENDIENTE, self.cola()[0])["intentos"], 0)
        self.assertIn("agy login", ai.estado(self.vault)["sesion_agente_mensaje"])
        self.ejecutar(respuesta([]))
        self.assertEqual(ai.estado(self.vault)["sesion_agente"], "ok")

    def test_propuesta_no_confiable_y_politica(self):
        self.hook()
        self.ejecutar("RESULTADO: aplicado falso", esperado="pendiente")
        self.ejecutar(respuesta([dict(NOTA, evidencia="inventada")]), esperado="pendiente")
        politica = ai.leer_json(ai.ruta_politica(self.base))
        politica["tipos_permitidos"] = ["entity"]
        ai.escribir_json_atomico(self.base, ai.ARCHIVO_POLITICA, politica)
        self.ejecutar(respuesta([NOTA]), esperado="revision")
        self.assertFalse((self.vault / ".raw/conversaciones").exists())

    def test_hosts_con_espera_y_consentimiento(self):
        config = ai.cargar_config(self.vault)
        config["ejecutar_automaticamente"] = True
        ai.escribir_json_atomico(self.base, ai.ARCHIVO_CONFIG, config)
        with patch.object(ai, "lanzar_ejecutor_desacoplado") as lanzar:
            for n, host in enumerate(HOSTS):
                sid = SID[:-1] + str(n)
                ruta = self.perfil / ".gemini" / host / "brain" / sid / RUTA_LOG
                ruta.parent.mkdir(parents=True)
                shutil.copyfile(self.trans, ruta)
                self.hook(conversationId=sid, rootConversationId=sid, transcriptPath=ruta_a_windows(ruta))
                self.assertEqual(lanzar.call_args.kwargs["espera"], 300)
                self.assertTrue(lanzar.call_args.kwargs["windows"])
        self.assertEqual(len(self.cola()), 3)

    def test_no_recupera_un_proyecto_excluido_al_reabrir(self):
        self.hook()
        self.assertEqual(len(self.cola()), 1)
        privada = self.perfil / "Privada"
        privada.mkdir()
        (privada / ".segundo-cerebro-ignorar").touch()
        with patch.object(ai, "leer_transcripcion") as leer:
            self.hook(workspacePaths=[ruta_a_windows(self.proyecto), ruta_a_windows(privada)])
            leer.assert_not_called()
        self.agregar(usuario("Contenido de otra carpeta"))
        self.hook()
        self.assertEqual(self.cola(), [])

    def test_git_no_confunde_exclusion_de_claude_con_antigravity(self):
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True)
        (self.vault / ".gitignore").write_text(".raw/conversaciones/claude-code/\n")
        self.assertEqual(ai.comprobar_git(self.vault)["estado"], "no_ignorado")
        self.assertEqual(self.activar()["git"]["estado"], "añadido")
        self.assertEqual(ai.comprobar_git(self.vault)["estado"], "ignorado")

    def test_no_mezcla_intentos_con_turnos_nuevos(self):
        self.hook()
        self.ejecutar("AGENT_TIMEOUT", None, "pendiente")
        primer_id, = self.cola()
        self.agregar(usuario("Ahora una segunda decisión."))
        self.hook()
        self.assertEqual(len(self.cola()), 2)
        self.assertEqual(ai.leer_metadatos(self.base, ai.PENDIENTE, primer_id)["intentos"], 1)

    def test_agrupa_mientras_espera(self):
        self.hook()
        primer_id, = self.cola()
        def pausa(_):
            self.assertTrue(ai.ejecutor_vivo(self.base))
            if self.cola() == [primer_id]:
                self.agregar(usuario("Necesitamos revisar las entregas cada lunes."))
                self.hook()
        with patch.object(ai, "lanzar_agente", return_value=(0, respuesta([NOTA]))) as agente:
            informe = ai.ejecutar(self.vault, esperar=1, dormir=pausa, environ=self.env)
            agente.assert_called_once()
        self.assertEqual(informe["reinicios_espera"], 1)
        self.assertEqual(len(self.cola(ai.HECHO)), 1)
        self.assertFalse(ai.estado_de_elemento(self.base, primer_id))

    def test_desactivar_durante_espera(self):
        self.hook()
        with patch.object(ai, "lanzar_agente") as agente:
            ai.ejecutar(self.vault, esperar=1, dormir=lambda _: ai.desactivar(self.vault), environ=self.env)
            agente.assert_not_called()

    def test_rechaza_otro_agente_y_opciones(self):
        for comando in [[str(self.exe), "--dangerously-skip-permissions"], ["agy.exe"], ["/tmp/claude.exe"]]:
            config = ai.cargar_config(self.vault)
            config["agente"]["comando"] = comando
            with self.assertRaises(ai.AutoingestaError):
                ai.validar_comando_agente(config, self.env)


if __name__ == "__main__":
    unittest.main()
