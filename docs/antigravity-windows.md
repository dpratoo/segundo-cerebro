# Autoingesta de Google Antigravity en Windows

La App, el IDE y la CLI de Antigravity comparten un [hook global de Google](https://antigravity.google/docs/hooks/).
Cuando termina un turno y el agente queda inactivo, el hook guarda el texto
nuevo en la cola local. Con la configuración inicial, una conversación entra
en la cola al alcanzar dos mensajes tuyos y 200 caracteres escritos por ti.
El ejecutor espera cinco minutos. Si llegan turnos de la misma conversación
antes del procesamiento, los agrupa cuando caben completos y reinicia la
espera hasta tres veces. Una conversación reanudada después de la ingesta
genera otra parte solo con lo nuevo.

La función está desactivada de fábrica. Cada bóveda admite **un proveedor
de autoingesta**. Si ya está configurada para Claude Code, la activación
de Antigravity se detiene con `PROVIDER_CONFLICT`. Escoge una bóveda distinta
para mantener separadas las conversaciones y las cuentas de cada proveedor.

## Antes de activar

1. Instala el núcleo de Segundo Cerebro en un disco local de Windows. Sigue
   los pasos 2B, 3C y 4 y el anexo F de la [instalación guiada](instalacion-con-ia.md).
   Necesitas WSL, Python 3.11 o superior en Ubuntu, el intermediario
   `python3.exe` actualizado y una bóveda inicializada. El núcleo escribe
   mediante WSL. Antigravity y Obsidian se ejecutan en Windows.
2. Instala la [CLI oficial de Antigravity](https://antigravity.google/docs/getting-started/?tab=cli)
   en Windows, incluso si conversas desde la App o el IDE. Comprueba en
   PowerShell que `agy --help` incluye `--input-format`, `--output-format`,
   `--json-schema`, `--settings` y `--disable-slash-commands`. Inicia sesión
   con `agy login`. La ejecución consume cuota de la cuenta de la CLI.
3. Decide qué proyectos excluir antes de habilitar el hook. Crea un archivo
   vacío `.segundo-cerebro-ignorar` en cada carpeta privada o en su carpeta
   superior. Si una carpeta abierta está excluida o WSL no puede acceder a
   ella, se omite la captura. La frase «no guardes esta conversación» descarta
   las partes por procesar. Lo ya ingerido permanece en la bóveda.

## Activar en PowerShell

Ajusta las rutas si cambiaste las del instalador. Mantén las variables en la
misma ventana para los siguientes comandos.

```powershell
$py = Join-Path $env:LOCALAPPDATA 'Programs\segundo-cerebro-puente\python3.exe'
$core = Join-Path $env:USERPROFILE '.local\share\segundo-cerebro\scripts\claude-obsidian.py'
$boveda = Join-Path $env:USERPROFILE 'segundo-cerebro'
& $py --version
& $py $core autoingesta activar --windows --proveedor antigravity --vault $boveda
```

Esto activa la política y la configuración de la bóveda. Comprueba
`agente_comando`, `transcript_roots` y `git`. Si `agy.exe` está en otra
carpeta, añade `--agy (Get-Command agy.exe).Source` a la activación.
Si Git muestra `versionadas` o `no_ignorado`, corrige la exclusión antes
de proseguir. La plantilla excluye `.raw/conversaciones/` y `.vault-meta/`.

**Para permitir la captura global** en todas las carpetas salvo las excluidas,
ejecuta también este comando. Puedes ejecutar directamente este segundo
comando si aceptas ambas acciones.

```powershell
& $py $core autoingesta activar --windows --proveedor antigravity --vault $boveda --instalar-hook
```

El instalador añade la entrada `segundo-cerebro-autoingesta` en
`%USERPROFILE%\.gemini\config\hooks.json`. Hace una copia del archivo
anterior, conserva los otros hooks y deja intacto un JSON inválido o una
entrada del mismo nombre con un comando distinto. Puedes repetir la
instalación. La llave `CLAUDE_OBSIDIAN_AUTOINGESTA=1` y la ruta de la
bóveda se fijan solo para el comando del hook. Las rutas del núcleo, el
puente y la bóveda deben ser compatibles con `cmd.exe`, sin `%` ni `!`.

## Comprobar y apagar

Abre una conversación nueva en un proyecto de prueba. En la CLI puedes
comprobar el hook con `/hooks`. Escribe dos mensajes de prueba que sumen
más de 200 caracteres y contengan una decisión. Espera a que termine la
respuesta. Comprueba que la cola pase de `pendiente` a `hecho` tras la espera
y que exista una fuente en `.raw\conversaciones\antigravity\`.

```powershell
& $py $core autoingesta estado --vault $boveda
& $py $core doctor --vault $boveda
```

Si la sesión figura como `sin_sesion`, ejecuta `agy login`. Para procesar
la cola sin esperar al siguiente turno, una vez que el ejecutor esté libre, usa
`& $py $core autoingesta ejecutar --vault $boveda --una-vez`. Los estados
`revision` y `fallido`, los reintentos y las exclusiones por patrón se
explican en la [guía común](autoingesta.md). Si añades `--no-ejecutar`
al activar, la cola queda en modo manual. Para volver a procesarla
automáticamente establece `ejecutar_automaticamente` en `true` en
`.vault-meta\autoingesta\config.json`.

Para detener la captura y el procesamiento sin borrar notas ni pendientes:

```powershell
& $py $core autoingesta desactivar --vault $boveda
```

Para retirar la otra llave, elimina únicamente la entrada
`segundo-cerebro-autoingesta` de `hooks.json`. Traslada la instalación
solo después de desactivar la bóveda anterior y retirar ese hook.

## Qué se guarda y qué recibe Google

- El evento `Stop` debe indicar `fullyIdle: true`. Se omiten los subagentes
  identificados por `rootConversationId` y las sesiones del ejecutor. Cada
  `transcriptPath` debe coincidir con el UUID y el archivo
  `brain/<UUID>/.system_generated/logs/transcript.jsonl` bajo
  `%USERPROFILE%\.gemini\antigravity`, `antigravity-ide` o `antigravity-cli`.
  La función depende de ese registro local y de los tipos de paso
  `USER_INPUT` y `PLANNER_RESPONSE`. Un turno truncado por el host solo
  aporta el texto disponible. Quedan fuera Gemini web y Gemini CLI.
- El hook conserva solicitudes explícitas y respuestas de texto. Descarta
  razonamiento, contexto adicional y resultados de herramientas. La redacción
  de secretos es parcial. Evita incluir credenciales o datos sensibles.
- El ejecutor envía a [Antigravity CLI en modo sin interfaz](https://antigravity.google/docs/cli/headless/)
  la parte redactada, incluidos proyecto, fechas e identificador de sesión.
  La entrega por entrada estándar evita pasar el texto por la línea de
  comandos. Pueden aplicarse la retención y los hooks de tu cuenta de Google.
  La ejecución utiliza un directorio temporal y [reglas de denegación](https://antigravity.google/docs/permissions/?tab=cli)
  para archivos, comandos, URL y MCP.
- El modelo propone notas y fragmentos de evidencia. Python verifica que los
  fragmentos aparezcan en la captura, genera las rutas y aplica una sola
  transacción con la política de la bóveda. Las notas del mismo tipo y nombre
  normalizado se amplían por anexión. Las afirmaciones son provisionales.
  Si no hay conocimiento duradero, queda registrada la fuente. Las notas y
  registros derivados pueden formar parte del respaldo en Git.
