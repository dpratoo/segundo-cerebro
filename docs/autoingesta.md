# Autoingesta de conversaciones

Para **Google Antigravity en Windows** sigue [esta guía](antigravity-windows.md).
La cola y la política son comunes. Cada bóveda usa un solo proveedor. Las
instrucciones de activación y los eventos siguientes corresponden a Claude Code.

## Claude Code

La autoingesta convierte cada conversación de Claude Code (la CLI, la pestaña
Code de la app de escritorio o la extensión del IDE) en notas atómicas de tu
bóveda, igual que si ejecutaras `/claude-obsidian:wiki-ingest` sobre ella. Nadie
tiene que invocar nada. Está **desactivada por defecto** y necesita dos
consentimientos explícitos.

## Cómo funciona

Hay dos etapas desacopladas:

1. **Captura** (hooks `SessionEnd` y `PreCompact`, sin IA, en pocos segundos).
   El hook lee la transcripción local de la sesión, la normaliza a Markdown
   (solo los turnos tuyos y las respuestas de texto del asistente; las
   herramientas aparecen como "usó la herramienta X", sin su contenido), redacta
   los secretos reconocibles y deja el resultado en
   `.vault-meta/autoingesta/pendiente/`. Al cerrar la sesión (`SessionEnd`)
   lanza el ejecutor en segundo plano. `PreCompact` solo captura la parte nueva
   antes de que Claude Code compacte la conversación.
2. **Ingesta** (ejecutor en segundo plano). Tras una espera de 5 minutos por
   defecto (se reinicia si llegan conversaciones nuevas), el ejecutor lanza
   `claude -p` sin interfaz con la skill wiki-ingest en modo autoingesta. El
   agente construye **una** transacción `ingest` que:
   - guarda la conversación en `.raw/conversaciones/claude-code/`;
   - crea o amplía (solo anexando) las notas atómicas: decisiones con su
     porqué, preferencias y hechos estables, personas, organizaciones y
     proyectos, compromisos con fecha, ideas y aprendizajes;
   - actualiza el índice, la bitácora, `wiki/hot.md` y los registros de
     fuentes y afirmaciones.

   La aplica con `workflow apply --policy`: en lugar de tu aprobación, una
   política determinista de la bóveda decide si el paquete es aceptable.
   Una conversación sin conocimiento duradero se registra igual como fuente,
   para que quede constancia y no se reintente.

Las conversaciones largas se capturan por partes: cada parte contiene solo los
turnos nuevos desde la anterior (y el texto que el asistente añadió al último
turno ya capturado). Si una parte no cabe en `max_bytes_conversacion` ni
recortando los turnos más largos, se registra en el log como
`CONVERSATION_TOO_LARGE`, se omite y la captura continúa con los turnos
siguientes. Si dos sesiones terminan a la vez y la captura no puede esperar a
la otra, queda aplazada en `recaptura/` y el ejecutor la repite. Las conversaciones muy cortas (por defecto,
menos de 2 turnos tuyos o menos de 200 caracteres escritos por ti) no se
capturan todavía y se acumulan con la parte siguiente.

## Doble consentimiento

Hacen falta las dos llaves; si falta cualquiera, el hook termina sin leer nada,
sin escribir nada y sin salida.

- **Llave 1, entorno:** `CLAUDE_OBSIDIAN_AUTOINGESTA=1`, normalmente en la
  sección `env` de `~/.claude/settings.json`, junto con
  `CLAUDE_OBSIDIAN_VAULT=<ruta absoluta de la bóveda>`. El hook exige las dos:
  nunca descubre la bóveda desde la carpeta de la sesión, porque un
  repositorio ajeno podría traer su propia configuración de autoingesta.
  Ten en cuenta que `CLAUDE_OBSIDIAN_VAULT` en el `env` global convierte esa
  bóveda en la bóveda por defecto de todas las skills del plugin en cualquier
  proyecto (tiene prioridad sobre `.claude-obsidian.json`). Si usas varias
  bóvedas, elige cuál recibe las conversaciones y pasa `--vault` explícito al
  trabajar con las demás.
- **Llave 2, bóveda:** `.vault-meta/autoingesta/config.json` con
  `"enabled": true`, que crea `autoingesta activar`.

El ejecutor marca su propio `claude -p` con
`CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR=1`, así que sus sesiones nunca se
capturan a sí mismas.

## Activar y desactivar

```bash
python3 "$CORE" autoingesta activar --vault /path/to/vault
```

Crea `config.json` y `politica.json` si no existen (nunca los sobrescribe) y
muestra las variables de entorno que faltan. `--no-ejecutar` deja la captura
activa pero sin lanzar el ejecutor; entonces procesas lo pendiente a mano con
`autoingesta ejecutar`. Después, añade las dos variables a
`~/.claude/settings.json` (haz antes una copia de seguridad de ese archivo),
junto con `CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS` (párrafo siguiente), y
abre una sesión nueva de Claude Code. La salida de `activar` lo recuerda en
`siguiente_paso`.

Claude Code da a los hooks de `SessionEnd` solo 1,5 segundos en total, y el
`timeout` de un hook de plugin no amplía ese presupuesto. Si el hook no
termina a tiempo, la última parte de la conversación no se captura. La
instalación guiada añade también `"CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS":
"20000"` a la sección `env`. En Windows nativo, con el intermediario hacia WSL,
es imprescindible: si WSL 2 está apagado, el primer hook tarda unos 7 segundos
en arrancarlo.

Para desactivar en una bóveda, sin tocar lo ya capturado:

```bash
python3 "$CORE" autoingesta desactivar --vault /path/to/vault
```

Para desactivarla en todas, quita `CLAUDE_OBSIDIAN_AUTOINGESTA` de
`~/.claude/settings.json`.

## Excluir una conversación o un proyecto

- **Por frase:** escribe en la conversación "no guardes esta conversación",
  "no guardes esta sesión" o "no ingieras esta conversación" (con o sin
  tildes). Se descarta la sesión entera: las partes futuras y también las
  partes anteriores que aún no se ingirieron (en `pendiente/`, `fallido/`,
  `revision/` o `procesando/`). Lo que ya está en `hecho/` ya se ingirió y no se
  deshace solo.
- **Por carpeta:** crea un archivo vacío `.segundo-cerebro-ignorar` en la
  carpeta del proyecto o en cualquier carpeta superior hasta tu carpeta
  personal.
- **Por configuración:** añade a `proyectos_excluidos` de
  `.vault-meta/autoingesta/config.json` el nombre de la carpeta del proyecto,
  un patrón (`cliente-*`) o una ruta (`~/trabajo/confidencial`).
  Con Claude Code para Windows, las rutas pueden escribirse en forma de
  Windows (`C:\Users\<usuario>\trabajo\confidencial` o
  `D:\clientes\confidencial`) y no se distinguen mayúsculas, también en
  proyectos fuera de tu perfil y en la captura manual. `~` es tu perfil de
  Windows (`C:\Users\<usuario>`) para los proyectos que están dentro de él, y
  ahí el archivo `.segundo-cerebro-ignorar` se busca hasta tu perfil; para un
  proyecto abierto dentro de Ubuntu (`\\wsl.localhost\Ubuntu\home\...`), `~`
  es tu carpeta personal de Ubuntu.

Las sesiones abiertas dentro de la propia bóveda sí se capturan. Con Claude
Code para Windows, una sesión abierta en una carpeta que Ubuntu no ve (una
carpeta de red `\\servidor\...`, otra distribución de WSL o una unidad sin
montar) no se captura, porque no se puede comprobar `.segundo-cerebro-ignorar`;
`ejecutor.log` lo anota.

## Privacidad

- **Redacción determinista antes de guardar:** claves de API y tokens con
  formatos conocidos (Anthropic, OpenAI, GitHub, AWS, Slack, Google, Stripe),
  JWT, claves privadas PEM (aunque falte la línea final), contraseñas dentro de
  URL (`esquema://usuario:contraseña@`), números de tarjeta que pasan la
  verificación de Luhn, valores tras `password`, `contraseña`, `clave`,
  `secret`, `token` o `api_key` seguidos de `:` o `=` (también con la clave
  entre comillas, como en JSON o YAML, y el valor entero si va entre comillas),
  y líneas `NOMBRE=valor` cuyo nombre contiene `KEY`, `TOKEN`, `SECRET` o
  `PASSWORD`. La salida de los comandos del modo bash (`!comando`) se descarta
  como la de cualquier herramienta; solo queda el comando. Se sustituyen por
  `[REDACTADO:<tipo>]`. Es una defensa razonable, no una garantía: no pegues
  secretos en una conversación que se vaya a guardar.
- **Local:** la captura ocurre en tu computadora. Los archivos de
  `.vault-meta/autoingesta/` tienen permisos 0600 y no siguen enlaces
  simbólicos.
- **Git:** la plantilla de la bóveda ignora `.raw/conversaciones/`, así que las
  conversaciones crudas no se suben a tu respaldo; las notas derivadas en
  `wiki/` sí. En una bóveda cuyo `.gitignore` es anterior, `autoingesta activar`
  añade `.raw/conversaciones/` a `.git/info/exclude` y lo informa en el campo
  `git` de su salida; `autoingesta estado` vuelve a comprobarlo.
- **Modelo:** la ingesta la hace Claude con tu cuenta, igual que cualquier otra
  sesión de Claude Code. No se envía nada a otros servicios.
- **Agente acotado:** el `claude -p` del ejecutor trabaja en un directorio
  temporal fuera de la bóveda, con un entorno mínimo, sin herramientas de red y
  sin poder escribir en la bóveda ni leer las transcripciones originales; Bash
  solo admite `workflow inspect` y `workflow apply` de la CLI. Con la marca
  `CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR=1`, que el ejecutor pone en el entorno
  del agente, la CLI exige `--policy` en esos dos comandos, rechaza
  `--approved-plan-sha256` en cualquiera (`AUTOINGESTA_POLICY_REQUIRED`) y
  solo acepta la bóveda de `CLAUDE_OBSIDIAN_VAULT`
  (`AUTOINGESTA_VAULT_MISMATCH`): el agente no puede aprobar su propio plan
  sin la política. `agente.comando` debe ejecutar `claude` y la configuración
  no acepta opciones que cambien sus permisos. Si el agente modifica `config.json` o `politica.json`, el ejecutor
  los restaura y deja el elemento en `revision/`.
- **Origen de los archivos del paquete:** con `--policy`, `workflow inspect` y
  `workflow apply` solo aceptan un `content_file` que, ya resuelto, esté en el
  directorio del paquete (el temporal del agente) o en `procesando/`
  (`CONTENT_FILE_NOT_ALLOWED` si no). La CLI lee ese archivo con sus propios
  permisos, no con los del agente: sin este límite, un paquete podría copiar
  en la bóveda cualquier archivo legible, como la transcripción de otra
  sesión.

## Costo

Cada conversación capturada consume una sesión de `claude -p` con tu
suscripción o tu cuenta de Claude Code, normalmente al cerrar la sesión. El
ejecutor procesa como mucho 5 conversaciones por lote (`max_por_lote`).

## Estados y diagnóstico

Cada conversación capturada pasa por estas carpetas de
`.vault-meta/autoingesta/`:

| Carpeta | Significado |
|---|---|
| `pendiente/` | Capturada, a la espera del ejecutor. |
| `procesando/` | El ejecutor la está ingiriendo. |
| `hecho/` | Ingerida; queda solo el registro con la operación y las rutas. |
| `fallido/` | Falló `max_intentos` veces (3 por defecto). |
| `revision/` | La política rechazó el paquete (última línea `RESULTADO: POLICY_REJECTED`): necesita revisión humana. |

```bash
python3 "$CORE" autoingesta estado --vault /path/to/vault
python3 "$CORE" autoingesta reintentar --vault /path/to/vault        # todo lo fallido y en revisión
python3 "$CORE" autoingesta reintentar --vault /path/to/vault ID     # un elemento
python3 "$CORE" autoingesta ejecutar --vault /path/to/vault --una-vez
python3 "$CORE" autoingesta capturar --vault /path/to/vault --transcripcion /path/to/session.jsonl
```

`estado` muestra si está activa, los conteos por carpeta, el último error, si
hay un ejecutor vivo, si hay capturas aplazadas, si Git ignora
`.raw/conversaciones/` y el SHA-256 de la política. Un elemento con metadatos
inválidos va a `fallido/` sin detener la cola. Cada reintento tras un rollback
usa un `operation_id` nuevo (`autoingesta-<id>-r<n>`). `doctor` añade un resumen
`autoingesta` cuando la carpeta existe. El registro del ejecutor está en
`.vault-meta/autoingesta/ejecutor.log` (se rota a 1 MiB).

Si el agente no puede lanzarse por un problema de configuración
(`AGENT_COMMAND_NOT_ALLOWED`, `AGENT_WINDOWS_UNAVAILABLE` o
`AGENT_PATH_NOT_SUPPORTED`), el elemento vuelve a `pendiente/` sin gastar un
intento, con el código en `ultimo_error`, y el lote se detiene. La parada
queda en `.vault-meta/autoingesta/parada.json`: `autoingesta estado` y el
resumen de `doctor` la muestran en `parada` (con `parada_mensaje`), el hook
`Stop` avisa en cada sesión y se borra sola en cuanto el agente vuelve a
poder lanzarse.
`AGENT_PATH_NOT_SUPPORTED` indica una ruta (la de la bóveda, la del plugin, la
de una raíz de transcripciones o, en Windows, la del perfil) que no cabe en las
reglas de permisos del agente: la CLI de Claude Code separa `--allowedTools` y
`--disallowedTools` en las comas y los espacios fuera de paréntesis y da el
paréntesis por cerrado en el primer `)`, así que un `)` de la ruta seguido,
más adelante, de un espacio o de una coma parte la regla (en la regla de la
CLI del plugin siempre lo hay: tras la ruta va ` workflow ...`); en las reglas
de archivos, `[ ] * ?` son comodines, `\` se lee como `/` y un espacio al
final de la ruta se descarta. `autoingesta activar` lo comprueba antes de
escribir nada. Una instalación de macOS o Linux que ya estaba activada con
una de esas rutas se detiene con este error hasta que mueves la bóveda (o la
carpeta afectada) a una ruta sin esos caracteres.

### Sesión del `claude` de la terminal

La ingesta la hace un `claude` de terminal sin interfaz (en Windows,
`claude.exe`), con un inicio de sesión **independiente** del de la app de
escritorio: haber iniciado sesión en la app no basta. Compruébalo con
`claude auth status` (debe mostrar `"loggedIn": true`) e inicia sesión una vez
con `claude auth login` en una terminal visible (en Windows, en PowerShell).

Si el agente termina con un código distinto de 0 o sin línea `RESULTADO:`, el
ejecutor ejecuta `<agente.comando sin -p> auth status` con un tiempo límite
corto (en modo Windows, con el mismo envoltorio de PowerShell que el agente).
Si responde `"loggedIn": false`, o si la salida de `auth status` o la del
agente contiene `Not logged in`, `OAuth session expired` o
`Failed to authenticate` (una sesión vencida puede seguir apareciendo como
iniciada), el error es `AGENT_NOT_LOGGED_IN`:

- el elemento vuelve a `pendiente/` **sin** contar el intento;
- el lote se detiene, para no gastar el resto de los pendientes;
- queda anotado en `ejecutor.log` y en `sesion_agente.json`.

`autoingesta estado` y el resumen `autoingesta` de `doctor` muestran el campo
`sesion_agente`: `sin_comprobar` (todavía no hubo una ingesta), `ok` o
`sin_sesion`. Con `sin_sesion` añaden `sesion_agente_mensaje`, que empieza por
"El comando claude de la terminal no tiene sesión: ejecuta claude auth login".
Después de iniciar sesión no hace falta `reintentar`: los elementos siguen en
`pendiente/` y se ingieren en la siguiente ejecución (al cerrar la próxima
conversación o con `autoingesta ejecutar`).

Mientras `sesion_agente` sea `sin_sesion`, el hook `Stop` muestra al final de
cada respuesta de Claude Code un aviso como este, para que la falta de sesión no
pase inadvertida:

```text
CLAUDE_OBSIDIAN_STATUS: autoingesta detenida (3 conversaciones en pendiente/ y 2 en fallido/). El comando claude de la terminal no tiene sesión: ejecuta claude auth login (…)
```

El aviso solo cuenta elementos: nunca incluye contenido, rutas ni
identificadores. Desaparece cuando el siguiente intento del ejecutor encuentra
la sesión, o al desactivar la autoingesta. Los elementos que ya estaban en
`fallido/` (por ejemplo, de una versión anterior que contaba esos intentos) no
vuelven solos: recupéralos con `autoingesta reintentar`.

## La política

`.vault-meta/autoingesta/politica.json` limita lo que puede aplicar el ejecutor
sin ti:

- solo operaciones `ingest` y solo para un elemento del ejecutor: el
  `operation_id` es `autoingesta-<id>` (con sufijo `-r<n>` en los reintentos)
  y ese elemento está en `procesando/`;
- exactamente una captura cruda, nueva, en el `destino_raw` del elemento y con
  el SHA-256 de la conversación redactada;
- un máximo de páginas nuevas y de bytes por página, y tipos de página
  permitidos (solo tipos enrutables: `concept`, `entity`, `question`,
  `session` y `source`);
- páginas existentes solo ampliadas al final, tras un salto de línea, sin
  cambiar ni quitar líneas de su frontmatter (salvo `updated`);
- `wiki/index.md` y cualquier otro catálogo de `workflow.catalogs`: solo se
  añaden líneas; las existentes se conservan en el mismo orden;
- registros de fuentes y afirmaciones: solo se añaden entradas; las anteriores
  quedan idénticas;
- `wiki/hot.md` sí se reescribe, porque es el contexto reciente acotado, y la
  bitácora debe conservar su historial;
- nada en `wiki/overview.md` ni en `wiki/meta/` salvo los registros;
- el paquete cita el SHA-256 exacto de la política en `approval_basis`.

`workflow apply --policy` solo acepta la política de la propia bóveda
(`.vault-meta/autoingesta/politica.json`) y solo con la autoingesta habilitada. Si editas la
política, su SHA-256 cambia y el ejecutor usa el nuevo en las siguientes
ingestas. Puedes ensayar un paquete sin escribir nada con
`workflow inspect --policy`.

## Windows

La captura y el ejecutor corren donde corre el núcleo de Python. En macOS, en
Linux y con Claude Code dentro de WSL (la rama 2C de la
[instalación guiada](instalacion-con-ia.md)) todo ocurre en ese mismo sistema.

### Claude Code para Windows (pestaña Code de la app o `claude.exe`)

Con Claude Code para Windows nativo, los hooks del plugin llaman a `python3`,
que es el intermediario del anexo F: reenvía cada llamada al Python de Ubuntu
(WSL). La autoingesta funciona así:

- **Captura.** El hook corre en Ubuntu. La transcripción y el `cwd` llegan por
  la entrada estándar con rutas de Windows
  (`C:\Users\<usuario>\.claude\projects\...`); el núcleo las traduce a
  `/mnt/c/Users/<usuario>/...`. El intermediario no toca la entrada estándar.
  `transcript_roots` también se acepta en forma de Windows (ahí `~` es el HOME
  de Ubuntu). El intermediario no reenvía `CLAUDE_CONFIG_DIR`: si existe en
  Windows, `activar --windows` lo pregunta a Windows, añade
  `<CLAUDE_CONFIG_DIR>\projects` a `transcript_roots` y devuelve en
  `settings_windows` el archivo donde van las variables del punto 4,
  `<CLAUDE_CONFIG_DIR>\settings.json` (no `%USERPROFILE%\.claude\settings.json`).
  Si cambias esa variable después, repite `activar --windows`.
- **Ejecutor.** Un proceso en segundo plano lanzado dentro de WSL puede morir
  cuando termina el `wsl.exe` del hook. Por eso, en modo Windows, el hook lo
  lanza desde Windows: `powershell.exe` (oculto) arranca con `Start-Process`
  `conhost.exe --headless wsl.exe -d <distro> --exec /usr/bin/env PATH=...
  HOME=... <python> ... autoingesta ejecutar`, el mismo envoltorio sin
  ventanas que usa el respaldo. `wsl.exe --exec` arranca con un entorno
  mínimo; por eso se le pasan de forma explícita `PATH`, `HOME`, el idioma y
  `CLAUDE_CONFIG_DIR` del hook. El hook no espera a PowerShell (solo un
  instante, para detectar un fallo inmediato) y anota en `ejecutor.log`
  cuánto tardó el lanzamiento. Si la interoperabilidad con Windows no está
  disponible, lo lanza dentro de WSL y lo anota (`WSL_INTEROP_UNAVAILABLE`).
  Con Claude Code de Linux dentro de WSL (rama 2C) el ejecutor se lanza dentro
  de WSL, como en Linux, y hereda el entorno del hook.
- **Agente.** El ejecutor llama al `claude.exe` de Windows
  (`agente.comando` = `["/mnt/c/Users/<usuario>/.local/bin/claude.exe", "-p"]`)
  en modo Windows:
  - el directorio de trabajo temporal está en `%LOCALAPPDATA%\Temp`, y todas
    las rutas del prompt, de `--add-dir` y de las reglas de permisos van en
    forma de Windows: `C:/...` en el prompt y en Bash, `//c/...` en las reglas
    `Edit(...)` y `Read(...)` (la documentación de permisos de Claude Code
    indica que en Windows las rutas se normalizan a `/c/...` y que una ruta
    absoluta en una regla empieza por `//`). Una raíz de transcripciones del
    disco de Linux se protege con `//wsl.localhost/<distro>/...` y
    `//wsl$/<distro>/...`; si no se conoce la distribución, el agente no se
    lanza;
  - `Read`, `Grep` y `Glob` no se conceden sin alcance: el agente lee sin
    permiso solo el temporal, la bóveda y la carpeta del plugin. Cualquier
    otra ruta, incluido un alias de las transcripciones (nombre corto 8.3,
    otras mayúsculas), necesitaría aprobación y, sin interfaz, se deniega. La
    herramienta `PowerShell` está denegada;
  - `claude.exe` no se lanza directamente: lo lanza un envoltorio de
    PowerShell que construye su entorno desde cero con una lista blanca (sin
    `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_PROJECT_DIR` ni el resto
    del entorno de la sesión que disparó el hook) y le añade
    `CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR=1` y `CLAUDE_OBSIDIAN_VAULT`.
    Conserva `SEGUNDO_CEREBRO_WSL_DISTRO` y `SEGUNDO_CEREBRO_WSL_PYTHON`, para
    que el intermediario que llama el agente use la misma distribución. El
    envoltorio aplica también el tiempo límite (`agente.timeout_segundos`): si
    se agota, termina el árbol de procesos de `claude.exe` (Git Bash,
    `python3.exe`, `wsl.exe`) con `taskkill /T /F` antes de devolver el
    elemento a la cola;
  - el agente usa `python3` (el intermediario) para la CLI.

  El modo Windows se activa cuando `agente.comando` termina en `.exe` y el
  núcleo corre en WSL. `"windows": true` o `false` dentro de `agente` lo
  fuerza o lo impide, pero debe coincidir con el ejecutable: el ejecutor
  rechaza `true` con un `claude` de Linux y `false` con `claude.exe` en WSL
  (`AGENT_COMMAND_NOT_ALLOWED`).
- **Fuente.** El paquete del agente nombra la conversación con su ruta de
  Windows en `content_file`; la CLI, que corre en WSL, la traduce al leerla.

Para activarla:

1. **Intermediario actualizado.** Debe reenviar `CLAUDE_OBSIDIAN_AUTOINGESTA`
   y `CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR` (anexo F de la instalación). Con
   uno anterior el hook no recibe la llave y no captura nada. Compruébalo con
   el programa, no con su fuente:
   ```powershell
   $env:CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR = '1'
   & "$env:LOCALAPPDATA\Programs\segundo-cerebro-puente\python3.exe" -c "import os; print(os.environ.get('CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR'))"
   Remove-Item Env:CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR
   ```
   Si tu distribución no se llama `Ubuntu` y acabas de instalar el
   intermediario, añade antes `$env:SEGUNDO_CEREBRO_WSL_DISTRO = '<distro>'`
   en esa misma ventana: el instalador guarda la variable para los programas
   que se abran después, no para los que ya estaban abiertos.
   Debe imprimir `1`. Si no, vuelve a crear `puente-python3.cs` desde el
   anexo F y repite `instalar-puente.ps1`, que lo recompila con el `csc.exe`
   de Windows.
2. **Sesión de `claude.exe`.** El inicio de sesión de la app no sirve para la
   CLI. Ejecuta una vez, en una ventana de PowerShell,
   `& "$env:USERPROFILE\.local\bin\claude.exe" auth login` (ver
   [Sesión del `claude` de la terminal](#sesión-del-claude-de-la-terminal)).
3. **Activar en la bóveda,** desde Git Bash y con rutas de Windows (el
   intermediario las traduce):
   `python3 "<ruta del núcleo>" autoingesta activar --windows --vault "C:\Users\<usuario>\segundo-cerebro"`.
   `--windows` es necesario porque dentro de WSL también puede correr Claude
   Code de Linux (rama 2C), que necesita la configuración de Linux. Con
   `--windows`, `activar` obtiene el perfil de Windows con
   `cmd.exe /u /c echo %USERPROFILE%`, añade
   `/mnt/c/Users/<usuario>/.claude/projects` a `transcript_roots` (y
   `<CLAUDE_CONFIG_DIR>/projects` si esa variable existe en Windows; sin
   cambiar las demás claves si `config.json` ya existía) y, si `agente.comando` es el
   de por defecto, pone `/mnt/c/Users/<usuario>/.local/bin/claude.exe` (la
   forma de WSL, la única que acepta el ejecutor). Falla sin escribir nada
   con `AGENT_WINDOWS_UNAVAILABLE` si no está dentro de WSL, si la bóveda no
   está en un disco de Windows, si no puede obtener el perfil, si
   `CLAUDE_CONFIG_DIR` de Windows apunta a una carpeta que Ubuntu no ve o si
   no existe `claude.exe`, y con `AGENT_PATH_NOT_SUPPORTED` si la ruta de la bóveda, del
   plugin o del perfil no cabe en las reglas de permisos del agente (ver
   Estados y diagnóstico). `--raiz-transcripciones` (repetible) añade otras
   raíces.
4. **Variables en `C:\Users\<usuario>\.claude\settings.json`** (o en
   `<CLAUDE_CONFIG_DIR>\settings.json` si esa variable existe en Windows: la
   ruta exacta está en `settings_windows`), con copia de seguridad, en la
   sección `env`:
   ```json
   "CLAUDE_OBSIDIAN_AUTOINGESTA": "1",
   "CLAUDE_OBSIDIAN_VAULT": "C:\\Users\\<usuario>\\segundo-cerebro",
   "CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS": "20000"
   ```
   La bóveda va en forma de Windows: el intermediario la traduce. La salida
   de `activar --windows` muestra los valores en `env_requerido` y
   `env_recomendado`, y la ruta del archivo en `settings_windows`. Sin la
   tercera variable, Claude Code corta el hook a los 1,5 s y el ejecutor
   puede no llegar a lanzarse.
5. Cierra y vuelve a abrir la app. La siguiente conversación que cierres se
   guardará unos minutos después; `autoingesta estado` muestra el avance.

Para procesar la cola a mano en Windows, ejecuta `autoingesta ejecutar` desde
una ventana de PowerShell o de Git Bash propia, no desde la herramienta Bash de
una sesión de Claude Code: el intermediario termina sus procesos cuando vence
el tiempo de esa herramienta.

## Limitaciones de esta fase

- Se admiten Claude Code y, en Windows, Antigravity. La pestaña Chat de la app
  de Claude, claude.ai, Codex y Gemini web quedan fuera de la captura.
- El ejecutor necesita un `python3.11` o superior y el comando `claude` en el
  PATH que ven los hooks. Si `claude` no está en ese PATH, pon su ruta completa
  en `agente.comando` de `config.json`. En Windows nativo, el Python es el de
  Ubuntu y el agente es `claude.exe` (ver la sección Windows).
- El ejecutor solo se lanza al terminar una sesión. Lo capturado en una
  compactación de una sesión que nunca termina bien (terminal cerrada a la
  fuerza) espera al siguiente cierre de cualquier sesión o a
  `autoingesta ejecutar`.
- `save` sigue siendo manual y con vista previa; la autoingesta no lo cambia.
