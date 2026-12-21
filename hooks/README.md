# Hooks de Claude Code

`hooks.json` es un adaptador delgado de Claude Code alrededor del núcleo portátil.

Los hooks requieren una versión actual de Claude Code: la forma ejecutable de los
hooks con `command` y `args` y los matchers `compact` y `fork` de `SessionStart`
que se usan más abajo la necesitan
(consulta el [contrato de hooks de Claude Code](https://code.claude.com/docs/en/hooks)).
Todos los hooks también necesitan un intérprete accesible como `python3` en `PATH`;
consulta la
[guía de Windows y WSL](../docs/windows-wsl.md#hooks-de-claude-code-y-python3-en-windows)
para la configuración en Windows nativo.

| Evento | Matcher | Comportamiento |
|---|---|---|
| `SessionStart` | `startup|resume|clear|compact|fork` | Silencioso por defecto. Con `CLAUDE_OBSIDIAN_SESSION_CONTEXT=1`, resuelve una bóveda real del usuario y emite un bloque de datos acotado y saneado de `wiki/hot.md`. Una bóveda configurada en el espacio de trabajo y ubicada fuera de ese proyecto también requiere una ruta exacta en `CLAUDE_OBSIDIAN_SESSION_CONTEXT_VAULT`. |
| `Stop` | no admitido / omitido | Emite un `systemMessage` JSON agregado y acotado cuando hace falta recuperación o cuando la autoingesta activada quedó detenida porque el `claude` de la terminal no tiene sesión o por un error de configuración del agente (solo cuenta los elementos en espera y da el código del error; el detalle está en `autoingesta estado`). Omite los identificadores de operación, las rutas y el contenido de las notas; en cualquier otro caso es silencioso. |
| `SessionEnd` | sin matcher (todos los motivos de cierre) | Autoingesta (`hook capture-session`). Silencioso y sin efecto salvo con doble consentimiento: `CLAUDE_OBSIDIAN_AUTOINGESTA=1` en el entorno y `.vault-meta/autoingesta/config.json` con `"enabled": true`. Con ambos, normaliza y redacta la parte nueva de la transcripción, la deja en `.vault-meta/autoingesta/pendiente/` y lanza el ejecutor desacoplado. Claude Code da 1,5 s en total a los hooks de `SessionEnd` y el `timeout` de 30 s del hook no amplía ese presupuesto: la instalación guiada sube `CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS` a 20000 (en Windows, con WSL 2 apagado, el primer hook tarda unos 7 s). |
| `PreCompact` | sin matcher (`manual` y `auto`) | Igual que `SessionEnd`, pero solo captura la parte nueva antes de compactar; no lanza el ejecutor. |

Todos son hooks de tipo `command` que usan un ejecutable más un arreglo de
argumentos y `${CLAUDE_PLUGIN_ROOT}` solo para ubicar el código del plugin. No
usan la caché del plugin como bóveda.

Las formas de respuesta siguen el [contrato de hooks de Claude Code](https://code.claude.com/docs/en/hooks)
vigente: un SessionStart con adhesión voluntaria puede agregar contexto mediante
stdout, mientras que las advertencias de Stop usan el campo `systemMessage` de
nivel superior admitido. Stop no tiene matcher porque ese evento no admite uno;
`SessionEnd` y `PreCompact` lo omiten para capturar en cualquier caso. Todos los
lectores rechazan las rutas con enlaces simbólicos y limitan la cantidad de
elementos que analizan y los bytes de salida.

Los hooks no escriben en `wiki/`, no actualizan `wiki/hot.md`, no preparan
archivos (stage), no hacen commits de Git, no ejecutan llamadas remotas y no
aplican transacciones. La autoingesta es la única excepción parcial, y solo con
doble consentimiento: `SessionEnd` y `PreCompact` dejan la conversación normalizada y
redactada en `.vault-meta/autoingesta/` (estado local, ignorado por Git y
reservado: ningún paquete puede escribir ahí) y `SessionEnd` lanza el ejecutor en
segundo plano. Quien escribe conocimiento es ese ejecutor, mediante
`claude -p` con la skill wiki-ingest y una única transacción `ingest` aplicada
con `workflow apply --policy`: la misma vía transaccional de siempre, con una
política determinista en lugar de la aprobación humana. El hook nunca lo hace
por sí mismo. Si la sesión la abrió el propio ejecutor
(`CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR=1`), el hook no captura nada. Consulta
[la guía de autoingesta](../docs/autoingesta.md).

**Divergencia respecto del proyecto original.** El proyecto original en inglés
no captura conversaciones: su contrato de producto declaraba "Automatic
transcript capture" como algo que no promete. Esta versión añade la captura como
adhesión explícita (`privacy_defaults.transcript_capture: "explicit_opt_in"` en
`config/product-contract.json`): sin las dos llaves, los hooks de autoingesta
salen con código 0 sin leer la transcripción, sin escribir nada y sin salida.

Los mismos flujos de trabajo siguen siendo utilizables en hosts que no admiten
los hooks de Claude.
