# Autoingesta de conversaciones de Claude Code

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
`~/.claude/settings.json` (haz antes una copia de seguridad de ese archivo) y
abre una sesión nueva de Claude Code.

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

Las sesiones abiertas dentro de la propia bóveda sí se capturan.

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
  solo admite `workflow inspect` y `workflow apply` de la CLI. `agente.comando`
  debe ejecutar `claude` y la configuración no acepta opciones que cambien sus
  permisos. Si el agente modifica `config.json` o `politica.json`, el ejecutor
  los restaura y deja el elemento en `revision/`.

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

La captura y el ejecutor corren donde corre el núcleo de Python. Funcionan
cuando Claude Code se ejecuta en macOS, en Linux o dentro de WSL (la rama 2C
de la [instalación guiada](instalacion-con-ia.md)), con la bóveda y las
variables de entorno en ese mismo sistema.

Con Claude Code para Windows nativo y el intermediario `python3` hacia Ubuntu,
la autoingesta **todavía no está disponible**: el intermediario solo reenvía
una lista cerrada de variables (no incluye `CLAUDE_OBSIDIAN_AUTOINGESTA`, así
que el hook se queda en silencio), la ruta de la transcripción llega en forma
de Windows y el ejecutor necesitaría un `claude` dentro de Ubuntu. Activarla en
la bóveda no hace daño, pero no capturará nada.

## Limitaciones de esta fase

- Solo Claude Code. Las conversaciones de la pestaña Chat de la app de Claude,
  de claude.ai, de Codex y de otros agentes no se capturan.
- El ejecutor necesita un `python3.11` o superior y el comando `claude` en el
  PATH que ven los hooks. Si `claude` no está en ese PATH, pon su ruta completa
  en `agente.comando` de `config.json`.
- El ejecutor solo se lanza al terminar una sesión. Lo capturado en una
  compactación de una sesión que nunca termina bien (terminal cerrada a la
  fuerza) espera al siguiente cierre de cualquier sesión o a
  `autoingesta ejecutar`.
- `save` sigue siendo manual y con vista previa; la autoingesta no lo cambia.
