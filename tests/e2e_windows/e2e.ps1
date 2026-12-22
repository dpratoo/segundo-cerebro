#Requires -Version 7.2
<#
.SYNOPSIS
    Prueba de punta a punta de la autoingesta con Claude Code para Windows.

.DESCRIPTION
    La ejecuta .github/workflows/e2e-windows.yml en una máquina Windows de
    GitHub Actions con WSL; cada paso del workflow corre un escenario.

    Primero reproduce la rama 2B de docs/instalacion-con-ia.md con los scripts
    de la propia guía: usuario de Ubuntu y /etc/wsl.conf, intermediario python3
    (anexo F) y plugin en la caché de Claude Code. Después recorre el camino
    completo de una conversación:

        hook SessionEnd (python3 = intermediario)
          → ejecutor desacoplado (powershell.exe → conhost --headless → wsl.exe)
          → envoltorio de PowerShell → claude.exe
          → workflow inspect/apply desde Git Bash con el intermediario.

    El agente es el claude.exe falso de claude_falso.cs, que hace con sus
    herramientas lo mismo que el agente real pero sin modelo. El escenario
    "real" usa el Claude Code real, sin sesión iniciada.

    Se niega a correr fuera de GitHub Actions: instala programas, cambia el PATH
    y las variables del usuario y crea archivos en el perfil de Windows.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('compilar', 'ubuntu', 'puente', 'plugin', 'preparar', 'ok', 'sin_sesion', 'tiempo',
        'unicode', 'guardas', 'antigravity', 'claude', 'real', 'final')]
    [string]$Escenario
)

Set-StrictMode -Version 1.0
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

if ($env:GITHUB_ACTIONS -ne 'true' -or -not $IsWindows) {
    [Console]::Error.WriteLine('e2e.ps1 solo corre en una máquina Windows de GitHub Actions.')
    exit 2
}

$UTF8 = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $UTF8
$OutputEncoding = $UTF8
$CULTURA = [System.Globalization.CultureInfo]::InvariantCulture

$REPO = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$DISTRO = if ($env:E2E_DISTRO) { $env:E2E_DISTRO } else { 'Ubuntu-24.04' }
$USUARIO_LINUX = 'cliente'
$RAIZ = Join-Path $env:USERPROFILE 'e2e'
$INST = Join-Path $RAIZ 'inst'
$LOGS = if ($env:E2E_LOGS) { $env:E2E_LOGS } else { Join-Path $env:RUNNER_TEMP 'e2e-logs' }
$PUENTE = Join-Path $env:LOCALAPPDATA 'Programs\segundo-cerebro-puente\python3.exe'
$PLUGIN = Join-Path $env:USERPROFILE '.claude\plugins\cache\segundo-cerebro\claude-obsidian\e2e'
$CLI = Join-Path $PLUGIN 'scripts\claude-obsidian.py'
# Como queda en hooks.json cuando Claude Code sustituye ${CLAUDE_PLUGIN_ROOT}.
$CLI_HOOK = "$PLUGIN/scripts/claude-obsidian.py"
$FALSO = Join-Path $RAIZ 'falso\claude.exe'
$CLAUDE_REAL = Join-Path $env:USERPROFILE '.local\bin\claude.exe'
$TEMP_WIN = Join-Path $env:LOCALAPPDATA 'Temp'
$GIT_BASH = Join-Path $env:ProgramFiles 'Git\bin\bash.exe'
$WSL = Join-Path $env:WINDIR 'System32\wsl.exe'
$POWERSHELL = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
$PREFIJO_TRABAJO = 'claude-obsidian-autoingesta-'
$ESQUEMA_CONFIG = 'claude-obsidian.autoingesta-config.v1'

$Fallos = [System.Collections.Generic.List[string]]::new()
$Actual = $null
New-Item -ItemType Directory -Force -Path $RAIZ, $LOGS | Out-Null

# ---------------------------------------------------------------------------
# Comprobaciones y utilidades

function Limpiar([string]$Texto) {
    # Comandos de flujo de trabajo de GitHub: %, CR y LF van escapados.
    return $Texto.Replace('%', '%25').Replace("`r", '%0D').Replace("`n", '%0A')
}

function Comprobar([bool]$Condicion, [string]$Mensaje) {
    if ($Condicion) {
        Write-Host "  ok: $Mensaje"
    } else {
        $Fallos.Add($Mensaje)
        Write-Host "::error::$(Limpiar $Mensaje)"
    }
}

function Exigir([bool]$Condicion, [string]$Mensaje) {
    if (-not $Condicion) { throw $Mensaje }
    Write-Host "  ok: $Mensaje"
}

function Avisar([string]$Mensaje) {
    Write-Host "::warning::$(Limpiar $Mensaje)"
}

function Recortar([string]$Texto, [int]$Limite = 2000) {
    if (-not $Texto) { return '' }
    if ($Texto.Length -le $Limite) { return $Texto }
    return $Texto.Substring(0, $Limite) + ' [...]'
}

# Propiedad de un objeto de ConvertFrom-Json o clave de un diccionario; nada si falta.
function Valor($Objeto, [string]$Nombre) {
    if ($null -eq $Objeto) { return }
    if ($Objeto -is [System.Collections.IDictionary]) {
        if ($Objeto.Contains($Nombre)) { return $Objeto[$Nombre] }
        return
    }
    $propiedad = $Objeto.PSObject.Properties[$Nombre]
    if ($null -ne $propiedad) { return $propiedad.Value }
}

function Get-Opcion([object[]]$Argv, [string]$Nombre) {
    for ($i = 0; $i + 1 -lt $Argv.Count; $i++) {
        if ($Argv[$i] -ceq $Nombre) { return $Argv[$i + 1] }
    }
}

function Write-Utf8([string]$Ruta, [string]$Texto) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Ruta) | Out-Null
    [System.IO.File]::WriteAllText($Ruta, $Texto, $UTF8)
}

# Lee un archivo entero sin impedir que otro proceso lo tenga abierto para
# escribir. Con WSL 2, el servidor 9P de Windows conserva un identificador de
# escritura de los archivos que escribió Linux, y File.ReadAllText, que solo
# comparte lectura, falla con "being used by another process".
function Read-Texto([string]$Ruta) {
    $flujo = [System.IO.FileStream]::new($Ruta, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read,
        [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete)
    try {
        return [System.IO.StreamReader]::new($flujo, $UTF8).ReadToEnd()
    } finally {
        $flujo.Dispose()
    }
}

function Read-Json([string]$Ruta) {
    if (-not (Test-Path -LiteralPath $Ruta)) { throw "no existe $Ruta" }
    return ConvertFrom-Json -InputObject (Read-Texto $Ruta)
}

# Falla con el código, stderr y stdout del proceso si no terminó como se esperaba.
function Assert-Codigo($Resultado, [string]$Que, [int]$Esperado = 0) {
    if ($Resultado.Codigo -ne $Esperado) {
        throw "$Que terminó con $($Resultado.Codigo) (se esperaba $Esperado). stderr: $(Recortar $Resultado.Errores 3000) stdout: $(Recortar $Resultado.Salida 3000)"
    }
    Write-Host "  ok: $Que (código $Esperado)"
}

function ConvertFrom-JsonSalida($Resultado, [string]$Que) {
    $objeto = $null
    try {
        if ($Resultado.Salida.Trim()) { $objeto = ConvertFrom-Json -InputObject $Resultado.Salida }
    } catch {
        $objeto = $null
    }
    if ($null -eq $objeto) {
        throw "$Que no devolvió JSON (código $($Resultado.Codigo)). stderr: $(Recortar $Resultado.Errores 3000) stdout: $(Recortar $Resultado.Salida 3000)"
    }
    return $objeto
}

# Líneas de un archivo que otro proceso puede estar escribiendo (el log del ejecutor).
function Get-Lineas([string]$Ruta) {
    if (-not (Test-Path -LiteralPath $Ruta)) { return }
    try {
        $texto = Read-Texto $Ruta
    } catch {
        return
    }
    foreach ($linea in $texto -split "`n") {
        $linea = $linea.TrimEnd("`r")
        if ($linea) { $linea }
    }
}

function ConvertTo-RutaWsl([string]$Ruta) {
    $completa = [System.IO.Path]::GetFullPath($Ruta)
    if ($completa -notmatch '^([A-Za-z]):\\(.*)$') { throw "ruta sin unidad: $Ruta" }
    return '/mnt/' + $Matches[1].ToLowerInvariant() + '/' + $Matches[2].Replace('\', '/')
}

function Join-Entorno([hashtable]$Base, [hashtable]$Extra) {
    $todo = @{}
    foreach ($clave in $Base.Keys) { $todo[$clave] = $Base[$clave] }
    foreach ($clave in $Extra.Keys) { $todo[$clave] = $Extra[$clave] }
    return $todo
}

function Wait-Condicion([scriptblock]$Condicion, [int]$Segundos) {
    $limite = [DateTime]::UtcNow.AddSeconds($Segundos)
    do {
        if (& $Condicion) { return $true }
        Start-Sleep -Milliseconds 500
    } while ([DateTime]::UtcNow -lt $limite)
    return [bool](& $Condicion)
}

# ---------------------------------------------------------------------------
# Procesos

# Lanza un proceso sin ventana, con la entrada en UTF-8 y la salida capturada.
# TuberiasAbiertas indica que, después de terminar, alguien (un proceso
# desacoplado que heredó los identificadores) sigue reteniendo su salida.
function Invoke-Proceso {
    param(
        [Parameter(Mandatory = $true)][string]$Archivo,
        [string[]]$Argumentos = @(),
        [string]$Entrada = '',
        [string]$Carpeta = $RAIZ,
        [hashtable]$Entorno = @{},
        [int]$Limite = 300,
        [int]$EsperaTuberias = 15,
        [string]$ComandoCmd
    )
    $psi = [System.Diagnostics.ProcessStartInfo]::new($Archivo)
    if ($ComandoCmd) {
        $psi.Arguments = '/d /s /c "' + $ComandoCmd + '"'
    } else {
        foreach ($argumento in $Argumentos) { $psi.ArgumentList.Add($argumento) }
    }
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = $UTF8
    $psi.StandardErrorEncoding = $UTF8
    $psi.WorkingDirectory = $Carpeta
    foreach ($nombre in @($Entorno.Keys)) {
        if ($null -eq $Entorno[$nombre]) {
            [void]$psi.Environment.Remove($nombre)
        } else {
            $psi.Environment[$nombre] = [string]$Entorno[$nombre]
        }
    }
    $reloj = [System.Diagnostics.Stopwatch]::StartNew()
    $proceso = [System.Diagnostics.Process]::Start($psi)
    try {
        $salida = $proceso.StandardOutput.ReadToEndAsync()
        $errores = $proceso.StandardError.ReadToEndAsync()
        if ($Entrada) {
            try {
                $bytes = $UTF8.GetBytes($Entrada)
                $proceso.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
            } catch [System.IO.IOException] {
                # Terminó sin leer su entrada (por ejemplo, un hook que no captura).
            }
        }
        try { $proceso.StandardInput.Close() } catch [System.IO.IOException] { }
        if (-not $proceso.WaitForExit($Limite * 1000)) {
            try { $proceso.Kill($true) } catch { }
            throw "$([System.IO.Path]::GetFileName($Archivo)) no terminó en $Limite s"
        }
        $ms = $reloj.ElapsedMilliseconds
        $cerradas = [System.Threading.Tasks.Task]::WaitAll(
            [System.Threading.Tasks.Task[]]@($salida, $errores), $EsperaTuberias * 1000)
        return [pscustomobject]@{
            Codigo = $proceso.ExitCode
            Salida = if ($salida.IsCompleted) { $salida.Result } else { '' }
            Errores = if ($errores.IsCompleted) { $errores.Result } else { '' }
            Ms = $ms
            TuberiasAbiertas = -not $cerradas
        }
    } finally {
        $proceso.Dispose()
    }
}

# Entorno de una app abierta desde el Explorador (la app de Claude): el PATH y
# las variables del usuario salen del registro, no del entorno de este paso.
function Get-EntornoApp {
    $maquina = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $usuario = [Environment]::GetEnvironmentVariable('Path', 'User')
    # Sin las rutas de módulos de PowerShell 7 que hereda este paso: con ellas,
    # Windows PowerShell 5.1 no carga sus propios módulos (Get-FileHash, CimCmdlets).
    $modulos = [Environment]::GetEnvironmentVariable('PSModulePath', 'User')
    if (-not $modulos) { $modulos = [Environment]::GetEnvironmentVariable('PSModulePath', 'Machine') }
    $modulos = @("$modulos" -split ';' | Where-Object { $_ -and $_ -notmatch '\\PowerShell\\' }) -join ';'
    return @{
        PATH = (@($maquina, $usuario) | Where-Object { $_ }) -join ';'
        PSModulePath = if ($modulos) { $modulos } else { $null }
        SEGUNDO_CEREBRO_WSL_DISTRO = [Environment]::GetEnvironmentVariable('SEGUNDO_CEREBRO_WSL_DISTRO', 'User')
        SEGUNDO_CEREBRO_WSL_PYTHON = [Environment]::GetEnvironmentVariable('SEGUNDO_CEREBRO_WSL_PYTHON', 'User')
        E2E_DISTRO = $null
        E2E_WSL = $null
        WSL_UTF8 = $null
        WSLENV = $null
    }
}

# python3 como lo encuentra una app: primero el PATH de la máquina y luego el del usuario.
function Resolve-Python3App {
    $todos = (@([Environment]::GetEnvironmentVariable('Path', 'Machine'),
            [Environment]::GetEnvironmentVariable('Path', 'User')) | Where-Object { $_ }) -join ';'
    foreach ($directorio in $todos -split ';') {
        $directorio = [Environment]::ExpandEnvironmentVariables($directorio.Trim().Trim('"'))
        if (-not $directorio) { continue }
        foreach ($extension in '.com', '.exe', '.bat', '.cmd') {
            try { $candidato = Join-Path $directorio ('python3' + $extension) } catch { continue }
            if (Test-Path -LiteralPath $candidato -PathType Leaf) { return $candidato }
        }
    }
}

function Invoke-Puente {
    param([string[]]$Argumentos, [string]$Entrada = '', [string]$Carpeta = $RAIZ, [hashtable]$Entorno = @{},
        [int]$Limite = 300)
    return Invoke-Proceso -Archivo $PUENTE -Argumentos $Argumentos -Entrada $Entrada -Carpeta $Carpeta `
        -Entorno (Join-Entorno (Get-EntornoApp) $Entorno) -Limite $Limite
}

function Invoke-Cli {
    param([string[]]$Argumentos, [string]$Carpeta = $RAIZ, [hashtable]$Entorno = @{}, [int]$Limite = 300)
    return Invoke-Puente -Argumentos (@($CLI) + $Argumentos) -Carpeta $Carpeta -Entorno $Entorno -Limite $Limite
}

function Invoke-Wsl {
    param([string[]]$Argumentos, [int]$Limite = 300)
    return Invoke-Proceso -Archivo $WSL -Argumentos $Argumentos -Entorno @{ WSL_UTF8 = '1' } -Limite $Limite
}

function Get-ProcesosCon([string[]]$Patrones) {
    $propio = $PID
    return @(Get-CimInstance -ClassName Win32_Process | Where-Object {
            $linea = $_.CommandLine
            if (-not $linea -or $_.ProcessId -eq $propio) { return $false }
            foreach ($patron in $Patrones) { if ($linea -like $patron) { return $true } }
            return $false
        })
}

function Get-Trabajos([string]$Temp) {
    if (-not (Test-Path -LiteralPath $Temp)) { return }
    Get-ChildItem -LiteralPath $Temp -Directory -Filter "$PREFIJO_TRABAJO*" | ForEach-Object { $_.FullName }
}

# ---------------------------------------------------------------------------
# Ventanas visibles: el guardado no debe mostrar ninguna consola.

$CODIGO_VENTANAS = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class E2eVentanas
{
    private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsProc callback, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr hWnd, StringBuilder text, int maxCount);

    // "<hwnd>|<pid>|<titulo>" de cada ventana de primer nivel visible.
    public static List<string> Visibles()
    {
        var lista = new List<string>();
        EnumWindows((hWnd, lParam) =>
        {
            if (IsWindowVisible(hWnd))
            {
                uint pid;
                GetWindowThreadProcessId(hWnd, out pid);
                var titulo = new StringBuilder(256);
                GetWindowText(hWnd, titulo, titulo.Capacity);
                lista.Add(hWnd.ToInt64() + "|" + pid + "|" + titulo);
            }
            return true;
        }, IntPtr.Zero);
        return lista;
    }
}
'@

function Start-Vigia {
    if (-not ('E2eVentanas' -as [type])) { Add-Type -TypeDefinition $CODIGO_VENTANAS }
    $inicial = [System.Collections.Generic.HashSet[long]]::new()
    foreach ($ventana in [E2eVentanas]::Visibles()) { [void]$inicial.Add([long]($ventana.Split('|')[0])) }
    $parar = Join-Path $RAIZ ('vigia-' + [guid]::NewGuid().ToString('N') + '.parar')
    $trabajo = Start-ThreadJob -ArgumentList $inicial, $parar, $CODIGO_VENTANAS -ScriptBlock {
        param($inicial, $parar, $codigo)
        if (-not ('E2eVentanas' -as [type])) { Add-Type -TypeDefinition $codigo }
        $vistas = @{}
        while (-not (Test-Path -LiteralPath $parar)) {
            foreach ($ventana in [E2eVentanas]::Visibles()) {
                $partes = $ventana.Split('|', 3)
                $hwnd = [long]$partes[0]
                if ($inicial.Contains($hwnd) -or $vistas.ContainsKey($hwnd)) { continue }
                $nombre = try { (Get-Process -Id ([int]$partes[1]) -ErrorAction Stop).ProcessName } catch { '?' }
                $vistas[$hwnd] = "$nombre (pid $($partes[1])): $($partes[2])"
            }
            Start-Sleep -Milliseconds 100
        }
        $vistas.Values
    }
    return [pscustomobject]@{ Trabajo = $trabajo; Parar = $parar }
}

function Stop-Vigia($Vigia) {
    if (-not $Vigia) { return }
    New-Item -ItemType File -Force -Path $Vigia.Parar | Out-Null
    $ventanas = @(Receive-Job -Job $Vigia.Trabajo -Wait -AutoRemoveJob)
    Remove-Item -LiteralPath $Vigia.Parar -Force -ErrorAction SilentlyContinue
    $cadena = '^(powershell|pwsh|conhost|OpenConsole|WindowsTerminal|wsl|wslhost|claude|bash|mintty|python3|cmd|taskkill) '
    $propias = @($ventanas | Where-Object { $_ -match $cadena })
    if ($propias.Count) {
        Comprobar $false "se vio una ventana durante el guardado: $($propias -join '; ')"
    } else {
        Comprobar $true 'ninguna ventana visible durante el guardado'
    }
    $otras = @($ventanas | Where-Object { $_ -notmatch $cadena })
    if ($otras.Count) { Write-Host "  otras ventanas nuevas: $($otras -join '; ')" }
}

# ---------------------------------------------------------------------------
# Bóveda, escenario, transcripción y hook

function New-Boveda([string]$Boveda) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Boveda) | Out-Null
    $generado = [DateTime]::UtcNow.AddMinutes(-2).ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", $CULTURA)
    $base = @('init', $Boveda, '--generated-at', $generado, '--operation-id', 'init-reviewed')
    $r = Invoke-Cli -Argumentos $base
    Assert-Codigo $r 'init (vista previa)'
    $plan = ConvertFrom-JsonSalida $r 'init (vista previa)'
    $sha = Valor $plan 'approved_plan_sha256'
    Exigir ([bool]$sha) 'init (vista previa) de la bóveda'
    $r = Invoke-Cli -Argumentos ($base + @('--approved-plan-sha256', $sha, '--apply'))
    Assert-Codigo $r 'init --apply'
    $hecho = ConvertFrom-JsonSalida $r 'init --apply'
    Exigir ($r.Codigo -eq 0 -and (Valor $hecho 'status') -eq 'complete' -and @(Valor $hecho 'changed_paths').Count -eq 14) `
        'init --apply crea las 14 rutas de la bóveda'
}

function New-Escenario {
    param(
        [Parameter(Mandatory = $true)][string]$Nombre,
        [string]$Carpeta,
        [string]$Boveda,
        [string]$Proyecto,
        [string]$Agente,
        [string]$Temp = $TEMP_WIN,
        [switch]$AgenteReal,
        [int]$Tiempo = 300,
        [string]$Modo = 'ok'
    )
    if (-not $Carpeta) { $Carpeta = Join-Path $RAIZ $Nombre }
    if (-not $Boveda) { $Boveda = Join-Path $Carpeta 'boveda' }
    if (-not $Proyecto) { $Proyecto = Join-Path $Carpeta 'proyecto' }
    if ($AgenteReal) { $Agente = $CLAUDE_REAL } elseif (-not $Agente) { $Agente = Join-Path $Carpeta 'falso\claude.exe' }
    $spool = Join-Path $Boveda '.vault-meta\autoingesta'
    $esc = [pscustomobject]@{
        Nombre = $Nombre
        Carpeta = $Carpeta
        Boveda = $Boveda
        BovedaWsl = ConvertTo-RutaWsl $Boveda
        Spool = $spool
        Log = Join-Path $spool 'ejecutor.log'
        Proyecto = $Proyecto
        Agente = $Agente
        Falso = -not $AgenteReal
        Llamadas = Join-Path (Split-Path -Parent $Agente) 'llamadas.jsonl'
        ModoArchivo = Join-Path (Split-Path -Parent $Agente) 'modo.txt'
        Temp = $Temp
        TrabajosPrevios = @(Get-Trabajos $Temp)
    }
    $script:Actual = $esc
    Write-Host "== Escenario $Nombre (bóveda $Boveda)"
    New-Item -ItemType Directory -Force -Path $Carpeta, $Proyecto, $Temp | Out-Null
    if ($esc.Falso) {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Agente) | Out-Null
        Copy-Item -LiteralPath $FALSO -Destination $Agente -Force
        Set-Modo $esc $Modo
    }
    New-Boveda $Boveda
    # config.json parcial previo: activar --windows solo añade lo que falta.
    $agenteConfig = [ordered]@{ timeout_segundos = $Tiempo }
    if ($esc.Falso) {
        $agenteConfig['comando'] = @((ConvertTo-RutaWsl $Agente), '-p')
        $agenteConfig['argumentos_extra'] = @()
    }
    $config = [ordered]@{ schema = $ESQUEMA_CONFIG; espera_segundos = 3; agente = $agenteConfig }
    Write-Utf8 (Join-Path $spool 'config.json') (ConvertTo-Json -InputObject $config -Depth 6)
    $r = Invoke-Cli -Argumentos @('autoingesta', 'activar', '--windows', '--vault', $Boveda)
    Assert-Codigo $r 'autoingesta activar --windows'
    $activar = ConvertFrom-JsonSalida $r 'autoingesta activar --windows'
    $comando = @(Valor $activar 'agente_comando')
    $requerido = Valor $activar 'env_requerido'
    $raices = @(Valor $activar 'transcript_roots')
    Comprobar ((Valor $activar 'windows') -eq $true) 'activar --windows responde en modo Windows ("windows": true)'
    Comprobar ((Valor $activar 'enabled') -eq $true) 'activar enciende la autoingesta'
    # Con el falso, agente.comando viene del config.json previo y activar solo
    # lo conserva; sin él, activar lo detecta en <perfil>\.local\bin.
    $origenComando = if ($esc.Falso) { 'se conserva el del config.json previo' } else { 'detectado en el perfil de Windows' }
    Comprobar ($comando.Count -eq 2 -and $comando[0] -eq (ConvertTo-RutaWsl $Agente) -and $comando[1] -eq '-p') `
        "agente.comando $origenComando ($($comando -join ' '))"
    $ajustes = Join-Path $env:USERPROFILE '.claude\settings.json'
    Comprobar ((Valor $activar 'settings_windows') -eq $ajustes) `
        "settings_windows sale del perfil de Windows que obtuvo activar ($(Valor $activar 'settings_windows'))"
    Comprobar ((Valor $requerido 'CLAUDE_OBSIDIAN_VAULT') -eq $Boveda) `
        "env_requerido con la bóveda en forma de Windows ($(Valor $requerido 'CLAUDE_OBSIDIAN_VAULT'))"
    Comprobar ($raices -contains (ConvertTo-RutaWsl (Join-Path $env:USERPROFILE '.claude\projects'))) `
        "transcript_roots incluye las conversaciones de Claude Code para Windows ($($raices -join ', '))"
    $guardada = Read-Json (Join-Path $spool 'config.json')
    Comprobar ((Valor $guardada 'espera_segundos') -eq 3 -and (Valor (Valor $guardada 'agente') 'timeout_segundos') -eq $Tiempo) `
        'activar conserva espera_segundos y timeout_segundos del config.json previo'
    return $esc
}

function Set-Modo($Esc, [string]$Modo) {
    Write-Utf8 $Esc.ModoArchivo $Modo
}

# Transcripción JSONL como la guarda Claude Code para Windows (con LF).
function New-Transcripcion([string]$Proyecto, [string]$SessionId) {
    $carpeta = Join-Path $env:USERPROFILE ('.claude\projects\' + ($Proyecto -replace '[^A-Za-z0-9]', '-'))
    $archivo = Join-Path $carpeta "$SessionId.jsonl"
    $turnos = @(
        'Quiero dejar decidido cómo validamos la autoingesta en Windows: la prueba recorre el hook, el ejecutor desacoplado y la bóveda, sin máquinas virtuales ni pasos manuales.',
        'Decidimos usar GitHub Actions con WSL porque es reproducible, no depende de licencias de virtualización y deja registros que cualquiera puede revisar después.',
        'Anota también que el claude.exe falso aplica la transacción con el intermediario python3 desde Git Bash, igual que el agente real con su herramienta Bash.'
    )
    $inicio = [DateTime]::UtcNow.AddMinutes(-15)
    $formato = "yyyy-MM-dd'T'HH:mm:ss.fff'Z'"
    $lineas = [System.Collections.Generic.List[string]]::new()
    for ($i = 0; $i -lt $turnos.Count; $i++) {
        $marca = $inicio.AddMinutes($i * 2)
        $usuario = [ordered]@{
            type = 'user'; sessionId = $SessionId; cwd = $Proyecto; timestamp = $marca.ToString($formato, $CULTURA)
            message = [ordered]@{ role = 'user'; content = $turnos[$i] }
        }
        $asistente = [ordered]@{
            type = 'assistant'; sessionId = $SessionId; cwd = $Proyecto
            timestamp = $marca.AddSeconds(30).ToString($formato, $CULTURA)
            message = [ordered]@{ role = 'assistant'; content = @([ordered]@{ type = 'text'; text = "Entendido. $($turnos[$i])" }) }
        }
        $lineas.Add((ConvertTo-Json -InputObject $usuario -Compress -Depth 8))
        $lineas.Add((ConvertTo-Json -InputObject $asistente -Compress -Depth 8))
    }
    Write-Utf8 $archivo (($lineas -join "`n") + "`n")
    return $archivo
}

# Lo que hace Claude Code para Windows al cerrar una conversación: ejecuta
# "python3" (el intermediario) con los argumentos de hooks.json, el JSON del
# evento en la entrada estándar y el entorno de la app más el de settings.json.
function Invoke-Hook {
    param(
        [Parameter(Mandatory = $true)]$Esc,
        [string]$Evento = 'SessionEnd',
        [Parameter(Mandatory = $true)][string]$SessionId,
        [string]$Proyecto,
        [hashtable]$Extra = @{}
    )
    if (-not $Proyecto) { $Proyecto = $Esc.Proyecto }
    $transcripcion = New-Transcripcion $Proyecto $SessionId
    $entrada = [ordered]@{ session_id = $SessionId; transcript_path = $transcripcion; cwd = $Proyecto; hook_event_name = $Evento }
    if ($Evento -eq 'SessionEnd') {
        $entrada['reason'] = 'prompt_input_exit'
    } else {
        $entrada['trigger'] = 'auto'
        $entrada['custom_instructions'] = ''
    }
    $entorno = Join-Entorno (Get-EntornoApp) @{
        CLAUDE_OBSIDIAN_AUTOINGESTA = '1'
        CLAUDE_OBSIDIAN_VAULT = $Esc.Boveda
        CLAUDECODE = '1'
        CLAUDE_CODE_ENTRYPOINT = 'claude-desktop'
        CLAUDE_PROJECT_DIR = $Proyecto
        CLAUDE_PLUGIN_ROOT = $PLUGIN
        # Testigos: el primero debe llegar a claude.exe (prefijo CLAUDE_CODE_); el segundo, no.
        CLAUDE_CODE_E2E_TESTIGO = '1'
        E2E_TESTIGO = '1'
    }
    $entorno = Join-Entorno $entorno $Extra
    $python3 = Resolve-Python3App
    if (-not $python3) { throw 'python3 no resuelve en el PATH de las apps' }
    $r = Invoke-Proceso -Archivo $python3 -Argumentos @($CLI_HOOK, 'hook', 'capture-session') `
        -Entrada (ConvertTo-Json -InputObject $entrada -Compress) -Carpeta $Proyecto -Entorno $entorno `
        -Limite 120 -EsperaTuberias 3
    Write-Host "  hook $Evento ($SessionId): $($r.Ms) ms"
    return $r
}

function Test-Hook($Resultado, [string]$Que = 'hook SessionEnd', [switch]$Frio) {
    Comprobar ($Resultado.Codigo -eq 0) "$Que termina con 0 (código $($Resultado.Codigo))"
    Comprobar (-not $Resultado.Salida.Trim()) "$Que no escribe nada en stdout"
    if ($Resultado.Errores.Trim()) { Avisar "$Que escribió en stderr: $(Recortar $Resultado.Errores 600)" }
    Comprobar (-not $Resultado.TuberiasAbiertas) `
        "$Que no deja abiertas sus tuberías (Claude Code no se queda esperando al ejecutor)"
    $sufijo = if ($Frio) { ' con WSL apagado' } else { '' }
    # La guía sube CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS a 20 s. Con WSL 2
    # apagado, el primer hook tarda unos 7 s; con WSL encendido, menos de 1,5 s.
    # Con WSL ya encendido, 9 s o más es una regresión aunque quepa en los 20 s.
    if ($Resultado.Ms -ge 20000) {
        Comprobar $false "$Que tardó $($Resultado.Ms) ms$sufijo; Claude Code le da 20 s (CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS)"
    } elseif ((-not $Frio) -and $Resultado.Ms -ge 9000) {
        Comprobar $false "$Que tardó $($Resultado.Ms) ms con WSL ya encendido"
    } elseif ($Resultado.Ms -ge 15000) {
        Avisar "$Que tardó $($Resultado.Ms) ms$sufijo, cerca de los 20 s que le da Claude Code"
    } elseif ($Resultado.Ms -ge 3000) {
        Avisar "$Que tardó $($Resultado.Ms) ms$sufijo"
    }
}

function Wait-FinEjecutor($Esc, [int]$Previos = 0, [int]$Segundos = 240) {
    $log = $Esc.Log
    $patron = '*autoingesta ejecutar*' + $Esc.BovedaWsl + '*'
    $termino = Wait-Condicion { @(Get-Lineas $log | Where-Object { $_ -match 'ejecutor terminado: ' }).Count -gt $Previos } $Segundos
    Comprobar $termino "el ejecutor termina en menos de $Segundos s"
    $sinProcesos = Wait-Condicion { @(Get-ProcesosCon @($patron)).Count -eq 0 } 30
    Comprobar $sinProcesos 'no queda ningún proceso del ejecutor'
}

function Get-IdCaptura([object[]]$Lineas, [string]$Evento) {
    foreach ($linea in $Lineas) {
        if ($linea -match "captura ([0-9a-f]+) $Evento parte 1") { return $Matches[1] }
    }
    throw "el log del ejecutor no registra la captura ($Evento)"
}

function Test-Secuencia([object[]]$Lineas, [string[]]$Patrones) {
    $desde = 0
    foreach ($patron in $Patrones) {
        $hallada = -1
        for ($i = $desde; $i -lt $Lineas.Count; $i++) {
            if ($Lineas[$i] -match $patron) { $hallada = $i; break }
        }
        Comprobar ($hallada -ge 0) "log: $patron"
        if ($hallada -ge 0) { $desde = $hallada + 1 }
    }
}

function Get-Elementos($Esc, [string]$Estado) {
    $directorio = Join-Path $Esc.Spool $Estado
    if (-not (Test-Path -LiteralPath $directorio)) { return }
    Get-ChildItem -LiteralPath $directorio -File -Filter '*.json' | ForEach-Object { $_.BaseName }
}

function Get-Llamadas($Esc) {
    if (-not $Esc.Falso) { return }
    Get-Lineas $Esc.Llamadas | ForEach-Object { ConvertFrom-Json -InputObject $_ }
}

function Test-SinTrabajos($Esc) {
    $restos = @(Get-Trabajos $Esc.Temp | Where-Object { $Esc.TrabajosPrevios -notcontains $_ })
    Comprobar ($restos.Count -eq 0) "el ejecutor borra su directorio de trabajo ($($restos -join ', '))"
}

# Argumentos, entorno y forma de lanzamiento de claude.exe, según el registro del falso.
function Test-LlamadaAgente($Esc, $Llamada) {
    $argv = @(Valor $Llamada 'argv')
    $valores = Valor $Llamada 'valores'
    $nombres = @(Valor $Llamada 'nombres')
    Comprobar ($argv.Count -gt 0 -and $argv[0] -ceq '-p') 'claude.exe recibe -p'
    Comprobar ((Get-Opcion $argv '--permission-mode') -ceq 'default') '--permission-mode default'
    Comprobar ((Get-Opcion $argv '--add-dir') -eq $Esc.Boveda) "--add-dir es la bóveda en forma de Windows ($(Get-Opcion $argv '--add-dir'))"
    $permitidas = [string](Get-Opcion $argv '--allowedTools')
    $prohibidas = [string](Get-Opcion $argv '--disallowedTools')
    Comprobar ($permitidas.Contains(' workflow inspect:*)') -and $permitidas.Contains(' workflow apply:*)')) `
        '--allowedTools permite workflow inspect y workflow apply'
    Comprobar ($prohibidas.Contains('PowerShell') -and $prohibidas.Contains('WebFetch')) '--disallowedTools prohíbe PowerShell y WebFetch'
    $prompt = [string]($argv | Where-Object { "$_".StartsWith('Eres el ejecutor') } | Select-Object -First 1)
    Comprobar ($prompt.Contains("- Bóveda: $($Esc.Boveda.Replace('\', '/'))")) `
        'el prompt llega intacto a claude.exe (tildes incluidas) con la bóveda en forma C:/'
    Comprobar ((Valor $Llamada 'padre') -eq 'powershell') "claude.exe lo lanza el envoltorio de PowerShell (padre: $(Valor $Llamada 'padre'))"
    Comprobar ((Valor $Llamada 'traspaso') -eq $false) 'el envoltorio borra su archivo de traspaso antes de lanzar claude.exe'
    Comprobar ((Valor $Llamada 'stdin') -eq 'eof:0') "la entrada estándar de claude.exe llega cerrada ($(Valor $Llamada 'stdin'))"
    $cwd = [string](Valor $Llamada 'cwd')
    Comprobar ($cwd.StartsWith((Join-Path $Esc.Temp $PREFIJO_TRABAJO), [StringComparison]::OrdinalIgnoreCase)) `
        "claude.exe corre en su directorio de trabajo temporal ($cwd)"
    Comprobar ((Valor $valores 'CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR') -eq '1') 'CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR=1 (protección contra bucles)'
    Comprobar ((Valor $valores 'CLAUDE_OBSIDIAN_VAULT') -eq $Esc.Boveda) `
        "CLAUDE_OBSIDIAN_VAULT en forma de Windows ($(Valor $valores 'CLAUDE_OBSIDIAN_VAULT'))"
    Comprobar ((Valor $valores 'SEGUNDO_CEREBRO_WSL_DISTRO') -eq $DISTRO) `
        "SEGUNDO_CEREBRO_WSL_DISTRO llega a claude.exe ($(Valor $valores 'SEGUNDO_CEREBRO_WSL_DISTRO'))"
    Comprobar ((Valor $valores 'CLAUDE_CODE_E2E_TESTIGO') -eq '1') 'las variables CLAUDE_CODE_* del entorno de la app llegan a claude.exe'
    foreach ($ausente in 'E2E_TESTIGO', 'CLAUDE_OBSIDIAN_AUTOINGESTA', 'WSLENV', 'WSL_UTF8', 'CLAUDECODE',
        'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_PROJECT_DIR', 'CLAUDE_PLUGIN_ROOT') {
        Comprobar ($nombres -notcontains $ausente) "$ausente no llega a claude.exe"
    }
}

function Test-BovedaIngerida($Esc, [string]$Id, [string]$Op) {
    $corto = $Id.Substring(0, 8)
    $recibo = Read-Json (Join-Path $Esc.Boveda ".vault-meta\transactions\$Op\changed-paths.json")
    $cambiadas = @(Valor $recibo 'changed_paths')
    Comprobar ((Valor $recibo 'status') -eq 'complete' -and $cambiadas.Count -eq 8) `
        "la transacción $Op está completa con 8 rutas ($($cambiadas.Count))"
    foreach ($ruta in "wiki/sources/conversacion-e2e-$corto.md", "wiki/concepts/decision-e2e-$corto.md") {
        Comprobar (Test-Path -LiteralPath (Join-Path $Esc.Boveda $ruta)) "existe $ruta"
    }
    $cruda = @($cambiadas | Where-Object { $_ -like '.raw/conversaciones/claude-code/*.md' })
    if ($cruda.Count -eq 1) {
        $sha = (Get-FileHash -LiteralPath (Join-Path $Esc.Boveda $cruda[0]) -Algorithm SHA256).Hash.ToLowerInvariant()
        $registro = Read-Json (Join-Path $Esc.Boveda 'wiki\meta\ledgers\source-ledger.json')
        $entradas = @((Valor $registro 'sources').PSObject.Properties | ForEach-Object { $_.Value } |
                Where-Object { (Valor (Valor $_ 'origin') 'locator') -eq $cruda[0] })
        Comprobar ($entradas.Count -eq 1 -and (Valor $entradas[0] 'content_sha256') -eq $sha) `
            "la fuente de .raw coincide con su entrada del registro de fuentes ($($cruda[0]))"
    } else {
        Comprobar $false "la transacción crea una sola fuente en .raw/conversaciones/claude-code/ ($($cruda -join ', '))"
    }
    $indice = Read-Texto (Join-Path $Esc.Boveda 'wiki\index.md')
    $bitacora = Read-Texto (Join-Path $Esc.Boveda 'wiki\log.md')
    Comprobar ($indice.Contains("[[wiki/sources/conversacion-e2e-$corto|") -and $indice.Contains("[[wiki/concepts/decision-e2e-$corto|")) `
        'el índice enlaza la fuente y la nota'
    Comprobar ($bitacora.Contains("] ingest | $Op")) 'la bitácora registra la ingesta'
    $r = Invoke-Cli -Argumentos @('lint', '--vault', $Esc.Boveda)
    $resumen = Valor (ConvertFrom-JsonSalida $r 'lint') 'summary'
    Comprobar ((Valor $resumen 'issues_found') -eq 0) "lint no encuentra problemas ($(Valor $resumen 'issues_found'))"
}

# Hook → ejecutor → claude.exe falso → transacción aplicada en la bóveda.
function Test-ConversacionGuardada($Esc, [string]$SessionId, [switch]$Frio) {
    if ($Frio) {
        # Como cuando la app cierra una conversación tras un rato sin usar WSL.
        $r = Invoke-Wsl -Argumentos @('--shutdown')
        Write-Host "  wsl --shutdown (código $($r.Codigo))"
    }
    $vigia = Start-Vigia
    try {
        $hook = Invoke-Hook -Esc $Esc -SessionId $SessionId
        Test-Hook $hook -Frio:$Frio
        $patron = '*autoingesta ejecutar*' + $Esc.BovedaWsl + '*'
        $vivo = Wait-Condicion { @(Get-ProcesosCon @($patron)).Count -gt 0 } 8
        Comprobar $vivo 'el ejecutor sigue vivo cuando el hook ya terminó'
        Wait-FinEjecutor $Esc
    } finally {
        Stop-Vigia $vigia
    }
    $lineas = @(Get-Lineas $Esc.Log)
    $id = Get-IdCaptura $lineas 'SessionEnd'
    $op = "autoingesta-$id"
    # El hook anota el lanzamiento cuando powershell.exe termina; el ejecutor, al
    # acabar su espera. Sus dos líneas no tienen un orden garantizado entre sí.
    Test-Secuencia $lineas @(
        "captura $id SessionEnd parte 1",
        'ejecutor lanzado desde Windows \(powershell\.exe, \d+ ms\)'
    )
    Test-Secuencia $lineas @(
        "captura $id SessionEnd parte 1",
        'ejecutor iniciado \(pid \d+\)',
        "agente $id operation_id $op \(claude\.exe de Windows\)",
        "salida del agente $id \(código 0\): .*RESULTADO: aplicado $op",
        "hecho $id",
        'ejecutor terminado: 1 elementos'
    )
    Comprobar (-not ($lineas -match 'CLIXML|WSL_INTEROP')) 'el log no tiene salida CLIXML ni avisos de interoperabilidad'
    Comprobar (@(Get-Elementos $Esc 'hecho') -contains $id) 'la conversación queda en hecho/'
    foreach ($estado in 'pendiente', 'procesando', 'fallido', 'revision') {
        Comprobar (@(Get-Elementos $Esc $estado).Count -eq 0) "$estado/ queda vacío"
    }
    Test-BovedaIngerida $Esc $id $op
    Test-SinTrabajos $Esc
    $llamadas = @(Get-Llamadas $Esc)
    Comprobar ($llamadas.Count -eq 1) "claude.exe se lanza una sola vez, sin auth status ($($llamadas.Count) llamadas)"
    if ($llamadas.Count -ge 1) { Test-LlamadaAgente $Esc $llamadas[0] }
}

function Close-Escenario($Esc) {
    if (-not $Esc) { return }
    Write-Host "--- ejecutor.log ($($Esc.Nombre)) ---"
    foreach ($linea in @(Get-Lineas $Esc.Log)) { Write-Host $linea }
    $destino = Join-Path $LOGS $Esc.Nombre
    New-Item -ItemType Directory -Force -Path $destino | Out-Null
    $rutas = [System.Collections.Generic.List[string]]::new()
    foreach ($ruta in @($Esc.Carpeta, $Esc.Boveda, $Esc.Proyecto, (Split-Path -Parent $Esc.Agente))) {
        # El claude.exe real no se copia a los registros.
        if (-not $Esc.Falso -and $ruta -eq (Split-Path -Parent $Esc.Agente)) { continue }
        if (-not (Test-Path -LiteralPath $ruta)) { continue }
        $dentro = $false
        foreach ($otra in $rutas) {
            if ($ruta.StartsWith($otra + '\', [StringComparison]::OrdinalIgnoreCase)) { $dentro = $true }
        }
        if (-not $dentro) { $rutas.Add($ruta) }
    }
    foreach ($ruta in $rutas) {
        Copy-Item -LiteralPath $ruta -Destination $destino -Recurse -Force -ErrorAction Continue
    }
}

# ---------------------------------------------------------------------------
# Escenarios de preparación

function Invoke-Compilar {
    $csc = @(
        (Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'),
        (Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe')
    ) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    Exigir ([bool]$csc) "csc.exe de .NET Framework 4 ($csc)"
    $carpeta = Split-Path -Parent $FALSO
    New-Item -ItemType Directory -Force -Path $carpeta | Out-Null
    $r = Invoke-Proceso -Archivo $csc -Argumentos @('/nologo', '/target:exe', '/platform:anycpu', '/optimize+',
        '/codepage:65001', '/r:System.Management.dll', "/out:$FALSO", (Join-Path $PSScriptRoot 'claude_falso.cs'))
    if ($r.Salida.Trim()) { Write-Host $r.Salida }
    Exigir ($r.Codigo -eq 0 -and (Test-Path -LiteralPath $FALSO)) 'claude.exe falso compilado'
    $agy = Join-Path $carpeta 'agy.exe'
    $r = Invoke-Proceso -Archivo $csc -Argumentos @('/nologo', '/target:exe', '/platform:anycpu',
        '/codepage:65001', "/out:$agy", (Join-Path $PSScriptRoot 'agy_falso.cs'))
    Assert-Codigo $r 'compilar agy.exe simulado'
    Exigir (Test-Path -LiteralPath $GIT_BASH) "Git Bash en $GIT_BASH"
    # Prueba rápida del falso, sin WSL.
    $modo = Join-Path $carpeta 'modo.txt'
    $llamadas = Join-Path $carpeta 'llamadas.jsonl'
    $r = Invoke-Proceso -Archivo $FALSO -Argumentos @('auth', 'status')
    Comprobar ($r.Codigo -eq 0 -and $r.Salida.Contains('"loggedIn": true')) 'auth status del falso con sesión'
    Write-Utf8 $modo 'sin_sesion'
    $r = Invoke-Proceso -Archivo $FALSO -Argumentos @('auth', 'status')
    Comprobar ($r.Codigo -eq 1 -and $r.Salida.Contains('"loggedIn": false')) 'auth status del falso sin sesión'
    $r = Invoke-Proceso -Archivo $FALSO -Argumentos @('-p', 'hola')
    Comprobar ($r.Codigo -eq 2 -and $r.Salida.Contains('RESULTADO: E2E_LLAMADA_INESPERADA')) `
        'el falso rechaza una llamada sin el prompt de la autoingesta'
    $registro = @(Get-Lineas $llamadas | ForEach-Object { ConvertFrom-Json -InputObject $_ })
    Comprobar ($registro.Count -eq 3 -and (Valor $registro[0] 'stdin') -eq 'eof:0' -and (Valor $registro[0] 'padre') -eq 'pwsh') `
        "el falso anota cada llamada con su entrada y su proceso padre ($($registro.Count))"
    Remove-Item -LiteralPath $modo, $llamadas -Force
}

# Paso 2B de la guía: usuario normal como predeterminado y metadatos en /mnt/c.
function Invoke-Ubuntu {
    $r = Invoke-Wsl -Argumentos @('--list', '--verbose')
    Write-Host $r.Salida
    if ($env:E2E_WSL) {
        Comprobar ($r.Salida -match ([regex]::Escape($DISTRO) + '\s+\S+\s+' + $env:E2E_WSL)) "$DISTRO corre con WSL $($env:E2E_WSL)"
    }
    $r = Invoke-Wsl -Argumentos @('-d', $DISTRO, '-u', 'root', '--exec', '/bin/sh', '-c',
        'grep PRETTY_NAME /etc/os-release; echo "--- /etc/wsl.conf:"; cat /etc/wsl.conf 2>/dev/null; true')
    Exigir ($r.Codigo -eq 0) "la distribución $DISTRO responde"
    Write-Host $r.Salida
    $uid = Invoke-Wsl -Argumentos @('-d', $DISTRO, '-u', 'root', '--exec', '/usr/bin/getent', 'passwd', '1000')
    $opcionUid = @('-u', '1000')
    if ($uid.Codigo -eq 0 -and $uid.Salida.Trim()) {
        Write-Host "  el UID 1000 ya existe ($($uid.Salida.Trim())): useradd sin -u, como dice la guía"
        $opcionUid = @()
    }
    $r = Invoke-Wsl -Argumentos (@('-d', $DISTRO, '-u', 'root', '--exec', '/usr/sbin/useradd', '-m', '-s', '/bin/bash') +
        $opcionUid + @('-G', 'adm,cdrom,sudo,dip,plugdev', $USUARIO_LINUX))
    Exigir ($r.Codigo -eq 0) "useradd crea el usuario $USUARIO_LINUX $(Recortar $r.Errores 400)"
    $contenido = @'
grep -q '^\[user\]' /etc/wsl.conf 2>/dev/null || printf '\n[user]\ndefault=USUARIO\n' >> /etc/wsl.conf
grep -q '^\[automount\]' /etc/wsl.conf 2>/dev/null || printf '\n[automount]\noptions = "metadata"\n' >> /etc/wsl.conf
'@
    $archivo = Join-Path $INST 'wsl-conf.sh'
    Write-Utf8 $archivo (($contenido -replace "`r`n", "`n").Replace('USUARIO', $USUARIO_LINUX) + "`n")
    $r = Invoke-Wsl -Argumentos @('-d', $DISTRO, '-u', 'root', '--exec', '/bin/sh', (ConvertTo-RutaWsl $archivo))
    Exigir ($r.Codigo -eq 0) "wsl.conf actualizado $(Recortar $r.Errores 400)"
    $r = Invoke-Wsl -Argumentos @('--terminate', $DISTRO)
    Exigir ($r.Codigo -eq 0) "wsl --terminate $DISTRO"
    $r = Invoke-Wsl -Argumentos @('-d', $DISTRO, '--exec', '/bin/sh', '-c', 'whoami; echo "$HOME"; grep " /mnt/c " /proc/mounts')
    Write-Host $r.Salida
    $lineas = @($r.Salida -split "`n" | ForEach-Object { $_.TrimEnd("`r") })
    Exigir ($lineas[0] -eq $USUARIO_LINUX) "el usuario predeterminado es $USUARIO_LINUX ($($lineas[0]))"
    Exigir ($r.Salida -match 'metadata') '/mnt/c montado con metadata'
    $r = Invoke-Wsl -Argumentos @('-d', $DISTRO, '--exec', '/usr/bin/python3', '-c',
        'import sys; print(sys.version.split()[0], sys.version_info >= (3, 11))')
    Exigir ($r.Codigo -eq 0 -and $r.Salida.Trim().EndsWith('True')) "Python 3.11 o superior en Ubuntu ($($r.Salida.Trim()))"
}

function Save-Anexo([string]$Nombre, [string]$Lenguaje, [string]$Destino, [switch]$Bom) {
    $lineas = [System.IO.File]::ReadAllLines((Join-Path $REPO 'docs\instalacion-con-ia.md'), $UTF8)
    $cerca = '```'
    $inicio = '**`' + $Nombre + '`**'
    $i = 0
    while ($i -lt $lineas.Count -and -not $lineas[$i].StartsWith($inicio)) { $i++ }
    while ($i -lt $lineas.Count -and $lineas[$i] -ne ($cerca + $Lenguaje)) { $i++ }
    $i++
    $contenido = [System.Collections.Generic.List[string]]::new()
    while ($i -lt $lineas.Count -and $lineas[$i] -ne $cerca) { $contenido.Add($lineas[$i]); $i++ }
    Exigir ($i -lt $lineas.Count -and $contenido.Count -gt 0) "anexo $Nombre extraído de la guía ($($contenido.Count) líneas)"
    $codificacion = if ($Bom) { [System.Text.UTF8Encoding]::new($true) } else { $UTF8 }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Destino) | Out-Null
    [System.IO.File]::WriteAllText($Destino, ($contenido -join "`n") + "`n", $codificacion)
}

# Anexo F de la guía: intermediario python3, con el instalador tal cual.
function Invoke-InstalarPuente {
    $fuente = Join-Path $INST 'puente-python3.cs'
    $instalador = Join-Path $INST 'instalar-puente.ps1'
    Save-Anexo 'puente-python3.cs' 'csharp' $fuente
    Save-Anexo 'instalar-puente.ps1' 'powershell' $instalador -Bom
    Save-Anexo 'activar-autoingesta-env.py' 'python' (Join-Path $INST 'activar-autoingesta-env.py')
    # Las apps buscan python3 primero en el PATH de la máquina: el Python de la
    # imagen del runner ganaría al intermediario (en un equipo de cliente, el
    # instalador lo detecta y se detiene).
    foreach ($directorio in [Environment]::GetEnvironmentVariable('Path', 'Machine') -split ';') {
        $directorio = [Environment]::ExpandEnvironmentVariables($directorio.Trim())
        if (-not $directorio -or $directorio -like '*\WindowsApps*') { continue }
        foreach ($nombre in 'python3.exe', 'python3.cmd', 'python3.bat') {
            try { $ruta = Join-Path $directorio $nombre } catch { continue }
            if (Test-Path -LiteralPath $ruta -PathType Leaf) {
                Rename-Item -LiteralPath $ruta -NewName "$nombre.e2e-apartado" -Force
                Write-Host "  apartado $ruta"
            }
        }
    }
    $r = Invoke-Proceso -Archivo $POWERSHELL -Argumentos @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $instalador,
        '-Fuente', $fuente, '-Distro', $DISTRO) -Entorno (Get-EntornoApp) -Limite 600
    Write-Host $r.Salida
    if ($r.Errores.Trim()) { Write-Host $r.Errores }
    Exigir ($r.Codigo -eq 0) "instalar-puente.ps1 termina con 0 (código $($r.Codigo))"
    Exigir (Test-Path -LiteralPath $PUENTE) "intermediario instalado en $PUENTE"
    Comprobar ($r.Salida -match 'python3 -> .*segundo-cerebro-puente') 'el instalador comprueba que python3 resuelve al intermediario'
    Comprobar ($r.Salida -match 'version: Python 3\.') "la comprobación del instalador usa la distribución $DISTRO"
    Comprobar ([Environment]::GetEnvironmentVariable('SEGUNDO_CEREBRO_WSL_DISTRO', 'User') -eq $DISTRO) `
        "SEGUNDO_CEREBRO_WSL_DISTRO=$DISTRO en las variables del usuario"
    $resuelto = Resolve-Python3App
    Comprobar ($resuelto -eq $PUENTE) "las apps resuelven python3 al intermediario ($resuelto)"
    $codigo = 'import os, sys; print(sys.version_info >= (3, 11)); print(os.getcwd()); print(sys.argv[1]); ' +
        'print(os.environ.get("CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR")); print(sys.stdin.read().strip()); ' +
        'print(sys.argv[2]); print(sys.argv[3])'
    # Una ruta UNC de otra distribución es otra carpeta: no se traduce.
    $propia = "\\wsl.localhost\$DISTRO\tmp"
    $ajena = '\\wsl.localhost\OtraDistro\srv'
    $r = Invoke-Puente -Argumentos @('-c', $codigo, 'C:\Windows\Temp', $propia, $ajena) -Entrada "ñandú`n" `
        -Entorno @{ CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR = '1' }
    $lineas = @($r.Salida -split "`n" | ForEach-Object { $_.TrimEnd("`r") })
    Write-Host "  intermediario ($($r.Ms) ms): $($lineas -join ' | ')"
    Exigir ($r.Codigo -eq 0) "el intermediario ejecuta el Python de Ubuntu $(Recortar $r.Errores 600)"
    Comprobar ($lineas[0] -eq 'True') 'Python 3.11 o superior a través del intermediario'
    Comprobar ($lineas[1] -eq (ConvertTo-RutaWsl $RAIZ)) "traduce la carpeta actual a /mnt/c ($($lineas[1]))"
    Comprobar ($lineas[2] -eq '/mnt/c/Windows/Temp') "traduce las rutas C:\ de los argumentos ($($lineas[2]))"
    Comprobar ($lineas[3] -eq '1') 'pasa CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR a Linux'
    Comprobar ($lineas[4] -eq 'ñandú') "pasa la entrada estándar en UTF-8 ($($lineas[4]))"
    Comprobar ($lineas[5] -eq '/tmp') "traduce las rutas \\wsl.localhost de su distribución ($($lineas[5]))"
    Comprobar ($lineas[6] -eq $ajena) "deja tal cual las rutas \\wsl.localhost de otra distribución ($($lineas[6]))"
    $r = Invoke-Puente -Argumentos @('-c', 'import sys; sys.exit(7)')
    Comprobar ($r.Codigo -eq 7) "devuelve el código de salida de Python ($($r.Codigo))"
}

# El plugin donde lo deja Claude Code al instalarlo desde el marketplace.
function Invoke-CopiarPlugin {
    if (Test-Path -LiteralPath $PLUGIN) { Remove-Item -LiteralPath $PLUGIN -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $PLUGIN | Out-Null
    $r = Invoke-Proceso -Archivo (Join-Path $env:WINDIR 'System32\robocopy.exe') -Argumentos @($REPO, $PLUGIN, '/E',
        '/XD', (Join-Path $REPO '.git'), '/NFL', '/NDL', '/NJH', '/NJS', '/NP')
    Exigir ($r.Codigo -lt 8) "robocopy copia el plugin (código $($r.Codigo))"
    Exigir (Test-Path -LiteralPath $CLI) "la CLI está en $CLI"
    $r = Invoke-Cli -Argumentos @('--help')
    Assert-Codigo $r 'la CLI responde a través del intermediario'
}

function Invoke-Preparar {
    Exigir (Test-Path -LiteralPath $PUENTE) 'intermediario instalado'
    Exigir (Test-Path -LiteralPath $CLI) 'plugin copiado'
    Exigir (Test-Path -LiteralPath $FALSO) 'claude.exe falso compilado'
    Exigir ((Resolve-Python3App) -eq $PUENTE) 'las apps resuelven python3 al intermediario'
    # El agente ejecuta sus comandos en Git Bash con el PATH que hereda de la app.
    $r = Invoke-Proceso -Archivo $GIT_BASH -Argumentos @('-c', 'command -v python3') -Entorno (Get-EntornoApp)
    Exigir ($r.Codigo -eq 0 -and $r.Salida -match 'segundo-cerebro-puente/python3') `
        "Git Bash resuelve python3 al intermediario ($($r.Salida.Trim()))"
}

# ---------------------------------------------------------------------------
# Escenarios de la autoingesta

function Invoke-EscenarioAntigravity {
    $boveda = Join-Path $RAIZ 'antigravity\Mi bóveda'
    $proyecto = Join-Path $RAIZ 'antigravity\Equipo Ámbar'
    New-Item -ItemType Directory -Force -Path $proyecto | Out-Null
    New-Boveda $boveda
    $agy = Join-Path $RAIZ 'falso\agy.exe'
    $r = Invoke-Cli -Argumentos @('autoingesta', 'activar', '--windows', '--proveedor', 'antigravity',
        '--vault', $boveda, '--agy', $agy, '--instalar-hook')
    Assert-Codigo $r 'activar Antigravity con el hook global'
    $config = Join-Path $boveda '.vault-meta\autoingesta\config.json'
    $datos = Read-Json $config
    $datos.espera_segundos = 1
    Write-Utf8 $config (ConvertTo-Json $datos -Depth 12)
    $hooks = Read-Json (Join-Path $env:USERPROFILE '.gemini\config\hooks.json')
    $cmd = $hooks.'segundo-cerebro-autoingesta'.Stop[0].command
    Exigir ([bool]$cmd) 'comando Stop instalado'
    $id = [Guid]::NewGuid().ToString()
    $ruta = Join-Path $env:USERPROFILE ".gemini\antigravity-ide\brain\$id\.system_generated\logs\transcript.jsonl"
    $pasos = @(
        @{type='USER_INPUT'; source='USER_EXPLICIT'; status='DONE'; content=('<USER_REQUEST>Usaremos el calendario del equipo. ñandú token=secreto123 ' + ('informe ' * 27) + '</USER_REQUEST><ADDITIONAL_METADATA>NO_EXPORTAR</ADDITIONAL_METADATA>')}
        @{type='PLANNER_RESPONSE'; source='MODEL'; status='DONE'; content='Entendido.'; thinking='NO_EXPORTAR'}
        @{type='USER_INPUT'; source='USER_EXPLICIT'; status='DONE'; content='<USER_REQUEST>Guarda los plazos en ese calendario.</USER_REQUEST>'}
    )
    Write-Utf8 $ruta (($pasos | ForEach-Object { ConvertTo-Json $_ -Compress }) -join [Environment]::NewLine)
    $evento = @{ hookEventName='Stop'; fullyIdle=$true; conversationId=$id; rootConversationId=$id
                 transcriptPath=$ruta; cwd=$proyecto; workspacePaths=@($proyecto) }
    $r = Invoke-Proceso -Archivo $env:ComSpec -ComandoCmd $cmd -Entrada (ConvertTo-Json $evento -Compress) -Entorno (Get-EntornoApp)
    Assert-Codigo $r 'Stop de Antigravity vía cmd.exe'
    $log = Join-Path $boveda '.vault-meta\autoingesta\ejecutor.log'
    Wait-FinEjecutor @{ Log=$log; BovedaWsl=(ConvertTo-RutaWsl $boveda) }
    if (Test-Path -LiteralPath $log) { Write-Host (Read-Texto $log) }
    $r = Invoke-Cli -Argumentos @('autoingesta', 'estado', '--vault', $boveda)
    $estado = ConvertFrom-JsonSalida $r 'estado de Antigravity'
    Exigir ($estado.contadores.hecho -eq 1) 'la política aprobó y el núcleo aplicó una transacción'
    $nota = Join-Path $boveda 'wiki\concepts\calendario-de-entregas.md'
    Exigir ((Read-Texto $nota).Contains('Usaremos el calendario del equipo.')) 'nota atómica de Antigravity'
    $archivos = @(Get-ChildItem -LiteralPath (Join-Path $boveda '.raw\conversaciones\antigravity') -Filter '*.md')
    Exigir ($archivos.Count -eq 1) 'una única conversación de Antigravity'
}

function Invoke-EscenarioOk {
    $e = New-Escenario -Nombre 'ok'
    Test-ConversacionGuardada $e -SessionId 'e2e-ok-0001' -Frio
}

function Invoke-EscenarioSinSesion {
    $e = New-Escenario -Nombre 'sin-sesion' -Modo 'sin_sesion'
    $vigia = Start-Vigia
    try {
        $hook = Invoke-Hook -Esc $e -SessionId 'e2e-sin-sesion-0001'
        Test-Hook $hook
        Wait-FinEjecutor $e
    } finally {
        Stop-Vigia $vigia
    }
    $lineas = @(Get-Lineas $e.Log)
    $id = Get-IdCaptura $lineas 'SessionEnd'
    Test-Secuencia $lineas @(
        "salida del agente $id \(código 1\): .*Invalid API key",
        'auth status del agente \(sesión False\)',
        "pendiente ${id}: AGENT_NOT_LOGGED_IN"
    )
    $meta = Read-Json (Join-Path $e.Spool "pendiente\$id.json")
    $intentos = Valor $meta 'intentos'
    Comprobar ($null -eq $intentos -or $intentos -eq 0) "AGENT_NOT_LOGGED_IN no cuenta como intento (intentos: $intentos)"
    Comprobar ((Valor $meta 'ultimo_error') -eq 'AGENT_NOT_LOGGED_IN') 'ultimo_error es AGENT_NOT_LOGGED_IN'
    $sesion = Read-Json (Join-Path $e.Spool 'sesion_agente.json')
    Comprobar ((Valor $sesion 'estado') -eq 'sin_sesion' -and (Valor $sesion 'windows') -eq $true) `
        'sesion_agente.json queda en sin_sesion, con windows true'
    $llamadas = @(Get-Llamadas $e)
    Comprobar ($llamadas.Count -eq 2) "claude.exe se lanza dos veces, el agente y auth status ($($llamadas.Count))"
    if ($llamadas.Count -ge 2) {
        $argv = @(Valor $llamadas[1] 'argv') -join ' '
        Comprobar ($argv -ceq 'auth status') "la segunda llamada es auth status, sin -p ($argv)"
        Comprobar ((Valor $llamadas[1] 'padre') -eq 'powershell') 'auth status también pasa por el envoltorio'
    }
    # En la conversación siguiente, el hook Stop avisa.
    $entorno = Join-Entorno (Get-EntornoApp) @{
        CLAUDE_OBSIDIAN_AUTOINGESTA = '1'
        CLAUDE_OBSIDIAN_VAULT = $e.Boveda
        CLAUDE_PROJECT_DIR = $e.Proyecto
        CLAUDE_PLUGIN_ROOT = $PLUGIN
    }
    $entrada = ConvertTo-Json -Compress -InputObject ([ordered]@{
            session_id = 'e2e-sin-sesion-0002'; cwd = $e.Proyecto; hook_event_name = 'Stop'; stop_hook_active = $false
        })
    $stop = Invoke-Proceso -Archivo (Resolve-Python3App) -Argumentos @($CLI_HOOK, 'hook', 'stop') -Entrada $entrada `
        -Carpeta $e.Proyecto -Entorno $entorno -Limite 60
    $mensaje = [string](Valor (ConvertFrom-JsonSalida $stop 'hook stop') 'systemMessage')
    Write-Host "  hook Stop ($($stop.Ms) ms): $mensaje"
    Comprobar ($mensaje.Contains('autoingesta detenida') -and $mensaje.Contains('PowerShell')) `
        'el hook Stop avisa que la autoingesta está detenida y que la sesión se inicia en PowerShell'
    # Con la sesión iniciada, el siguiente intento guarda la conversación.
    Set-Modo $e 'ok'
    $r = Invoke-Cli -Argumentos @('autoingesta', 'ejecutar', '--vault', $e.Boveda, '--esperar', '0') -Limite 600
    Comprobar ($r.Codigo -eq 0) "autoingesta ejecutar termina con 0 (código $($r.Codigo)) $(Recortar $r.Errores 600)"
    Comprobar (@(Get-Elementos $e 'hecho') -contains $id) 'el siguiente intento guarda la conversación'
    $sesion = Read-Json (Join-Path $e.Spool 'sesion_agente.json')
    Comprobar ((Valor $sesion 'estado') -eq 'ok') 'sesion_agente.json vuelve a ok'
    Test-SinTrabajos $e
}

function Invoke-EscenarioTiempo {
    $e = New-Escenario -Nombre 'tiempo' -Modo 'duerme' -Tiempo 15
    $vigia = Start-Vigia
    try {
        $hook = Invoke-Hook -Esc $e -SessionId 'e2e-tiempo-0001'
        Test-Hook $hook
        Wait-FinEjecutor $e -Segundos 300
    } finally {
        Stop-Vigia $vigia
    }
    $lineas = @(Get-Lineas $e.Log)
    $id = Get-IdCaptura $lineas 'SessionEnd'
    Test-Secuencia $lineas @(
        "agente $id operation_id autoingesta-$id \(claude\.exe de Windows\)",
        "salida del agente $id \(código None\): .*AGENT_TIMEOUT",
        "pendiente ${id}: AGENT_TIMEOUT \(intento 1\)"
    )
    Comprobar (-not ($lineas -match 'auth status del agente')) 'tras un tiempo agotado no se consulta auth status'
    $llamadas = @(Get-Llamadas $e)
    Comprobar ($llamadas.Count -eq 1) "claude.exe se lanza una sola vez ($($llamadas.Count))"
    $vivos = @(Get-ProcesosCon @('*--e2e-hijo*', '*--e2e-nieto*', ('*' + $e.Agente + '*')))
    $detalle = ($vivos | ForEach-Object { "$($_.Name) $($_.ProcessId)" }) -join ', '
    Comprobar ($vivos.Count -eq 0) "taskkill /T termina claude.exe y sus descendientes ($detalle)"
    Test-SinTrabajos $e
}

# Rutas con espacios y caracteres no ASCII en la bóveda, el proyecto, el perfil
# (claude.exe en <perfil>\.local\bin) y su carpeta temporal.
function Invoke-EscenarioUnicode {
    $perfil = Join-Path $RAIZ 'Perfil Ñandú'
    $e = New-Escenario -Nombre 'unicode' -Boveda (Join-Path $RAIZ 'Bóveda Ñandú e2e') `
        -Proyecto (Join-Path $RAIZ 'Proyecto Ñandú') -Agente (Join-Path $perfil '.local\bin\claude.exe') `
        -Temp (Join-Path $perfil 'AppData\Local\Temp')
    Test-ConversacionGuardada $e -SessionId 'e2e-unicode-0001'
}

function Invoke-EscenarioGuardas {
    $e = New-Escenario -Nombre 'guardas'
    # La sesión del propio ejecutor no se guarda.
    $r = Invoke-Hook -Esc $e -SessionId 'e2e-guardas-ejecutor' -Extra @{ CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR = '1' }
    Test-Hook $r -Que 'hook con CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR=1'
    Comprobar (@(Get-Elementos $e 'pendiente').Count -eq 0) 'la sesión del ejecutor no se captura'
    # Una sesión abierta en un directorio de trabajo del ejecutor tampoco.
    $trabajo = Join-Path $e.Carpeta ($PREFIJO_TRABAJO + 'prueba')
    New-Item -ItemType Directory -Force -Path $trabajo | Out-Null
    $r = Invoke-Hook -Esc $e -SessionId 'e2e-guardas-trabajo' -Proyecto $trabajo
    Test-Hook $r -Que 'hook desde un directorio de trabajo del ejecutor'
    Comprobar (@(Get-Elementos $e 'pendiente').Count -eq 0) 'la sesión abierta en un directorio de trabajo del ejecutor no se captura'
    Comprobar (-not (@(Get-Lineas $e.Log) -match 'ejecutor lanzado')) 'sin conversaciones pendientes no se lanza el ejecutor'
    # PreCompact captura, pero nunca lanza el ejecutor.
    $r = Invoke-Hook -Esc $e -Evento 'PreCompact' -SessionId 'e2e-guardas-compactar'
    Test-Hook $r -Que 'hook PreCompact'
    $lineas = @(Get-Lineas $e.Log)
    Comprobar (@($lineas -match 'captura [0-9a-f]+ PreCompact parte 1').Count -eq 1) 'PreCompact captura la conversación'
    Comprobar (@(Get-Elementos $e 'pendiente').Count -eq 1) 'la conversación queda en pendiente/'
    Comprobar (-not ($lineas -match 'ejecutor lanzado')) 'PreCompact no lanza el ejecutor'
    Start-Sleep -Seconds 3
    Comprobar (@(Get-ProcesosCon @('*autoingesta ejecutar*' + $e.BovedaWsl + '*')).Count -eq 0) 'no hay ningún ejecutor en marcha'
}

# Claude Code real con el instalador oficial (paso 3A de la guía) y el paso 6B.4.
function Invoke-InstalarClaude {
    $r = Invoke-Proceso -Archivo $POWERSHELL -Argumentos @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command',
        'irm https://claude.ai/install.ps1 | iex') -Entorno (Get-EntornoApp) -Limite 900
    Write-Host (Recortar $r.Salida 3000)
    if ($r.Errores.Trim()) { Write-Host (Recortar $r.Errores 3000) }
    Exigir (Test-Path -LiteralPath $CLAUDE_REAL) "Claude Code instalado en $CLAUDE_REAL"
    $settings = Join-Path $env:USERPROFILE '.claude\settings.json'
    $datos = [ordered]@{}
    if (Test-Path -LiteralPath $settings) {
        $datos = ConvertFrom-Json -InputObject (Read-Texto $settings) -AsHashtable
    }
    if (-not $datos.Contains('env')) { $datos['env'] = [ordered]@{} }
    # Sin actualizaciones ni tráfico opcional en la máquina de pruebas.
    $datos['env']['DISABLE_AUTOUPDATER'] = '1'
    $datos['env']['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'] = '1'
    Write-Utf8 $settings (ConvertTo-Json -InputObject $datos -Depth 10)
    $entorno = @{ DISABLE_AUTOUPDATER = '1' }
    $r = Invoke-Proceso -Archivo $CLAUDE_REAL -Argumentos @('--version') -Entorno $entorno -Limite 120
    Write-Host "  claude --version: $($r.Salida.Trim())"
    Exigir ($r.Codigo -eq 0) 'claude.exe --version termina con 0'
    $r = Invoke-Proceso -Archivo $CLAUDE_REAL -Argumentos @('auth', 'status') -Entorno $entorno -Limite 120
    Write-Host "  claude auth status (código $($r.Codigo)): $(Recortar $r.Salida 600)"
    Comprobar ($r.Codigo -ne 0 -and $r.Salida -match '"loggedIn"\s*:\s*false') `
        'auth status sin sesión: JSON con "loggedIn": false y código distinto de 0'
    # Paso 6B.4: activar-autoingesta-env.py con el Python de Ubuntu, sin el intermediario.
    $boveda = Join-Path $RAIZ 'ok\boveda'
    $r = Invoke-Wsl -Argumentos @('-d', $DISTRO, '--exec', '/usr/bin/python3',
        (ConvertTo-RutaWsl (Join-Path $INST 'activar-autoingesta-env.py')), (ConvertTo-RutaWsl $settings), $boveda)
    Write-Host $r.Salida
    Exigir ($r.Codigo -eq 0) "activar-autoingesta-env.py termina con 0 $(Recortar $r.Errores 600)"
    $valores = Valor (Read-Json $settings) 'env'
    Comprobar ((Valor $valores 'CLAUDE_OBSIDIAN_AUTOINGESTA') -eq '1') 'settings.json: CLAUDE_OBSIDIAN_AUTOINGESTA=1'
    Comprobar ((Valor $valores 'CLAUDE_OBSIDIAN_VAULT') -eq $boveda) "settings.json: CLAUDE_OBSIDIAN_VAULT en forma de Windows ($(Valor $valores 'CLAUDE_OBSIDIAN_VAULT'))"
    Comprobar ((Valor $valores 'CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS') -eq '20000') 'settings.json: CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS=20000'
    Comprobar ((Valor $valores 'DISABLE_AUTOUPDATER') -eq '1') 'settings.json conserva lo que ya tenía'
    $copias = @(Get-ChildItem -LiteralPath (Split-Path -Parent $settings) -Filter 'settings.json.antes-autoingesta-*')
    Comprobar ($copias.Count -eq 1) "hace una copia de seguridad de settings.json ($($copias.Count))"
}

function Invoke-EscenarioReal {
    Exigir (Test-Path -LiteralPath $CLAUDE_REAL) "Claude Code real instalado en $CLAUDE_REAL"
    $e = New-Escenario -Nombre 'real' -AgenteReal -Tiempo 180
    $vigia = Start-Vigia
    try {
        $hook = Invoke-Hook -Esc $e -SessionId 'e2e-real-0001'
        Test-Hook $hook
        Wait-FinEjecutor $e -Segundos 420
    } finally {
        Stop-Vigia $vigia
    }
    $lineas = @(Get-Lineas $e.Log)
    $id = Get-IdCaptura $lineas 'SessionEnd'
    $salida = [string](@($lineas -match "salida del agente $id ") | Select-Object -First 1)
    Comprobar ($salida -and $salida -notmatch 'unknown option|unknown argument|unexpected argument|error: option') `
        "claude.exe real acepta las opciones del ejecutor: $(Recortar $salida 600)"
    Test-Secuencia $lineas @(
        "agente $id operation_id autoingesta-$id \(claude\.exe de Windows\)",
        'auth status del agente \(sesión False\)',
        "pendiente ${id}: AGENT_NOT_LOGGED_IN"
    )
    $sesion = Read-Json (Join-Path $e.Spool 'sesion_agente.json')
    Comprobar ((Valor $sesion 'estado') -eq 'sin_sesion' -and (Valor $sesion 'windows') -eq $true) `
        'sesion_agente.json queda en sin_sesion, con windows true'
    Test-SinTrabajos $e
}

function Invoke-Final {
    $restos = @(Get-ProcesosCon @('*autoingesta ejecutar*', '*--e2e-hijo*', '*--e2e-nieto*', ('*' + $PREFIJO_TRABAJO + '*'),
            ('*' + $RAIZ + '\*claude.exe*'), ('*' + $CLAUDE_REAL + '*')))
    foreach ($proceso in $restos) {
        Write-Host "  resto: $($proceso.Name) (pid $($proceso.ProcessId)): $(Recortar $proceso.CommandLine 400)"
    }
    Comprobar ($restos.Count -eq 0) "no quedan procesos de la autoingesta ($($restos.Count))"
    # Con WSL 2 los procesos de Linux corren en la VM y no aparecen en Win32_Process.
    $r = Invoke-Wsl -Argumentos @('-d', $DISTRO, '-u', 'root', '--exec', '/bin/ps', '-eo', 'pid=,etimes=,args=')
    $linux = @("$($r.Salida)" -split "`n" | Where-Object { $_ -match 'claude-obsidian\.py|autoingesta|claude\.exe' })
    foreach ($linea in $linux) { Write-Host "  resto en Linux: $(Recortar $linea.Trim() 400)" }
    Comprobar ($r.Codigo -eq 0 -and $linux.Count -eq 0) "no quedan procesos de la autoingesta dentro de $DISTRO ($($linux.Count))"
    $registros = @(Get-ChildItem -LiteralPath $RAIZ -Recurse -File -Filter 'ejecutor.log' -ErrorAction SilentlyContinue)
    $clixml = [System.Collections.Generic.List[string]]::new()
    foreach ($registro in $registros) {
        try {
            if ((Read-Texto $registro.FullName).Contains('CLIXML')) { $clixml.Add($registro.FullName) }
        } catch {
            Comprobar $false "se puede leer $($registro.FullName): $($_.Exception.Message)"
        }
    }
    Comprobar ($registros.Count -gt 0 -and $clixml.Count -eq 0) `
        "ningún ejecutor.log tiene salida CLIXML de PowerShell ($($registros.Count) registros; $($clixml -join ', '))"
    $trabajos = @(Get-Trabajos $TEMP_WIN)
    Comprobar ($trabajos.Count -eq 0) "no quedan directorios de trabajo en la carpeta temporal ($($trabajos -join ', '))"
    foreach ($origen in @($INST, (Join-Path $env:USERPROFILE '.claude\projects'), (Join-Path $env:USERPROFILE '.claude\settings.json'))) {
        if (Test-Path -LiteralPath $origen) { Copy-Item -LiteralPath $origen -Destination $LOGS -Recurse -Force -ErrorAction Continue }
    }
}

# ---------------------------------------------------------------------------

$escenarios = @{
    compilar = { Invoke-Compilar }
    ubuntu = { Invoke-Ubuntu }
    puente = { Invoke-InstalarPuente }
    plugin = { Invoke-CopiarPlugin }
    preparar = { Invoke-Preparar }
    antigravity = { Invoke-EscenarioAntigravity }
    ok = { Invoke-EscenarioOk }
    sin_sesion = { Invoke-EscenarioSinSesion }
    tiempo = { Invoke-EscenarioTiempo }
    unicode = { Invoke-EscenarioUnicode }
    guardas = { Invoke-EscenarioGuardas }
    claude = { Invoke-InstalarClaude }
    real = { Invoke-EscenarioReal }
    final = { Invoke-Final }
}

Write-Host "e2e.ps1 -Escenario $Escenario (distribución $DISTRO)"
try {
    & $escenarios[$Escenario]
} catch {
    $Fallos.Add($_.Exception.Message)
    Write-Host "::error::$(Limpiar "escenario ${Escenario}: $($_.Exception.Message)")"
    Write-Host $_.ScriptStackTrace
} finally {
    try {
        Close-Escenario $Actual
    } catch {
        Write-Host "no se pudieron guardar los registros: $($_.Exception.Message)"
    }
}

if ($Fallos.Count -gt 0) {
    Write-Host ''
    Write-Host "Escenario ${Escenario}: fallaron $($Fallos.Count) comprobaciones."
    foreach ($fallo in $Fallos) { Write-Host "  - $fallo" }
    exit 1
}
Write-Host "Escenario ${Escenario}: todo correcto."
exit 0
