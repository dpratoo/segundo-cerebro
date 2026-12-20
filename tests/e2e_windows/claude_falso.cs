// claude_falso.cs: claude.exe falso para la prueba E2E de la autoingesta en Windows.
//
// Lo compila .github/workflows/e2e-windows.yml con el csc.exe de .NET Framework 4
// (C# 5; /codepage:65001) y el ejecutor de la autoingesta lo usa como agente en
// lugar de Claude Code. Como lo lanza el envoltorio de PowerShell, recibe los
// mismos argumentos, la misma carpeta actual y el mismo entorno filtrado que el
// claude.exe real. Los textos con tilde van escapados (\u00f3) para no depender
// de la codificacion con la que se compile.
//
// - El modo sale de modo.txt, junto al exe: ok (por defecto), sin_sesion o duerme.
// - Cada llamada se anota en llamadas.jsonl, junto al exe: argumentos, linea de
//   ordenes, carpeta actual, proceso padre, nombres de variables de entorno y el
//   valor de unas pocas variables que no son secretas.
// - "auth status": responde como `claude auth status` (JSON con loggedIn).
// - ok: hace con sus herramientas lo mismo que el agente real. Arma el paquete con
//   tests/e2e_windows/armar_paquete.py y ejecuta en Git Bash los comandos
//   workflow inspect y workflow apply que trae el prompt, con el intermediario
//   python3. Termina con la linea RESULTADO.
// - sin_sesion: falla como claude sin sesion iniciada (sin linea RESULTADO).
// - duerme: lanza un hijo y un nieto y duerme mas que el tiempo limite; el
//   envoltorio debe terminar todo el arbol con taskkill /T.

using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Management;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

internal static class ClaudeFalso
{
    private static readonly UTF8Encoding Utf8 = new UTF8Encoding(false);
    private static readonly string Dir = AppDomain.CurrentDomain.BaseDirectory;
    private const string GitBash = @"C:\Program Files\Git\bin\bash.exe";

    // Variables cuyo valor se anota. Ninguna es secreta; las que deben faltar
    // tambien estan aqui para que el registro muestre si llegaron.
    private static readonly string[] Visibles =
    {
        "CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR", "CLAUDE_OBSIDIAN_VAULT", "CLAUDE_OBSIDIAN_AUTOINGESTA",
        "SEGUNDO_CEREBRO_WSL_DISTRO", "SEGUNDO_CEREBRO_WSL_PYTHON", "CLAUDE_CODE_E2E_TESTIGO",
        "E2E_TESTIGO", "WSLENV", "WSL_UTF8", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_PROJECT_DIR", "CLAUDE_PLUGIN_ROOT",
    };

    private static int Main(string[] args)
    {
        try
        {
            return Ejecutar(args);
        }
        catch (Exception e)
        {
            Escribir("claude falso: error inesperado: " + e.GetType().Name + ": " + e.Message +
                     "\nRESULTADO: E2E_FALSO_ERROR\n");
            return 70;
        }
    }

    private static int Ejecutar(string[] args)
    {
        if (args.Length == 2 && (args[0] == "--e2e-hijo" || args[0] == "--e2e-nieto"))
        {
            // Descendientes de la prueba del tiempo limite.
            if (args[0] == "--e2e-hijo")
            {
                Lanzar("--e2e-nieto " + args[1]);
            }
            Thread.Sleep(600000);
            return 0;
        }

        string modo = LeerModo();
        Registrar(args, modo);

        if (args.Length == 2 && args[0] == "auth" && args[1] == "status")
        {
            if (modo == "sin_sesion")
            {
                Escribir("{\n  \"loggedIn\": false,\n  \"authMethod\": \"none\",\n  \"apiProvider\": \"firstParty\"\n}\n");
                return 1;
            }
            Escribir("{\n  \"loggedIn\": true,\n  \"authMethod\": \"claude.ai\",\n  \"apiProvider\": \"firstParty\"\n}\n");
            return 0;
        }

        string prompt = null;
        foreach (string a in args)
        {
            if (a.StartsWith("Eres el ejecutor", StringComparison.Ordinal))
            {
                prompt = a;
                break;
            }
        }
        if (prompt == null)
        {
            Escribir("claude falso: llamada sin el prompt de la autoingesta\nRESULTADO: E2E_LLAMADA_INESPERADA\n");
            return 2;
        }
        File.WriteAllText(Path.Combine(Dir, "ultimo-prompt.txt"), prompt, Utf8);

        if (modo == "sin_sesion")
        {
            Escribir("Invalid API key \u00b7 Please run /login\n");
            return 1;
        }
        if (modo == "duerme")
        {
            Lanzar("--e2e-hijo " + Dato(prompt, "operation_id"));
            Thread.Sleep(600000);
            return 0;
        }
        return Agente(args, prompt);
    }

    // Lo que haria el agente real: armar el paquete, inspeccionarlo y aplicarlo.
    private static int Agente(string[] args, string prompt)
    {
        var salida = new StringBuilder("claude falso (e2e): modo ok\n");
        string op = Dato(prompt, "operation_id");
        string trabajo = Dato(prompt, "Directorio de trabajo").TrimEnd('/');
        Match cli = Regex.Match(Dato(prompt, "CLI"), "^(\\S+) \"(.+)\"$");
        if (!cli.Success)
        {
            return Fin(salida, "E2E_PROMPT_INVALIDO", "linea CLI inesperada");
        }
        string python = cli.Groups[1].Value;
        string script = cli.Groups[2].Value;

        string cwd = Environment.CurrentDirectory;
        if (!MismaRuta(cwd, trabajo))
        {
            return Fin(salida, "E2E_CWD_DISTINTO", "la carpeta actual " + cwd + " no es el directorio de trabajo " + trabajo);
        }

        string inspect = Comando(prompt, "inspect");
        string apply = Comando(prompt, "apply");
        string permitidas = Opcion(args, "--allowedTools") ?? "";
        foreach (string comando in new[] { inspect, apply })
        {
            string prefijo = comando.Substring(0, comando.IndexOf(" <paquete>", StringComparison.Ordinal));
            if (!permitidas.Contains("Bash(" + prefijo + ":*)"))
            {
                return Fin(salida, "E2E_REGLA_AUSENTE", "--allowedTools no permite " + prefijo);
            }
        }

        // Paso 3 del prompt: el paquete y los borradores van al directorio de trabajo.
        File.WriteAllText(Path.Combine(cwd, "prompt.txt"), prompt, Utf8);
        int corte = script.LastIndexOf("/scripts/", StringComparison.Ordinal);
        if (corte < 0)
        {
            return Fin(salida, "E2E_PROMPT_INVALIDO", "la CLI no esta en scripts/");
        }
        string ayudante = script.Substring(0, corte) + "/tests/e2e_windows/armar_paquete.py";
        string texto;
        int codigo = Bash(op, "armar", python + " \"" + ayudante + "\" \"" + trabajo + "/prompt.txt\"", salida, out texto);
        if (codigo != 0)
        {
            salida.Append(Recortar(texto, 1500)).Append('\n');
            return Fin(salida, "E2E_PAQUETE", "armar_paquete.py termino con " + codigo);
        }

        // Pasos 4 y 5: inspect con la ruta relativa (prueba --cd del intermediario)
        // y apply con la ruta de Windows completa (prueba su traduccion).
        codigo = Bash(op, "inspect", inspect.Replace("<paquete>", "paquete.json"), salida, out texto);
        if (codigo != 0)
        {
            salida.Append(Recortar(texto, 1500)).Append('\n');
            Match err = Regex.Match(texto, "ERR ([A-Z][A-Z0-9_]+):");
            string motivo = err.Success
                ? err.Groups[1].Value
                : (Regex.IsMatch(texto, "\"workflow_complete\":\\s*false") ? "WORKFLOW_INCOMPLETE" : "POLICY_REJECTED");
            return Fin(salida, motivo, "workflow inspect termino con " + codigo);
        }
        codigo = Bash(op, "apply", apply.Replace("<paquete>", "\"" + trabajo + "/paquete.json\""), salida, out texto);
        if (codigo != 0)
        {
            salida.Append(Recortar(texto, 1500)).Append('\n');
            Match err = Regex.Match(texto, "ERR ([A-Z][A-Z0-9_]+):");
            return Fin(salida, err.Success ? err.Groups[1].Value : "WORKFLOW_APPLY_FAILED", "workflow apply termino con " + codigo);
        }
        salida.Append("RESULTADO: aplicado ").Append(op).Append('\n');
        Escribir(salida.ToString());
        return 0;
    }

    // Ejecuta un comando en Git Bash, como la herramienta Bash de Claude Code.
    // La salida completa queda en <operation_id>-<nombre>.txt, junto al exe.
    private static int Bash(string op, string nombre, string comando, StringBuilder resumen, out string texto)
    {
        string cwd = Environment.CurrentDirectory;
        string archivo = Path.Combine(cwd, nombre + ".sh");
        File.WriteAllText(archivo, comando + "\n", Utf8);
        var psi = new ProcessStartInfo(GitBash, Citar(archivo.Replace('\\', '/')));
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.WorkingDirectory = cwd;
        psi.RedirectStandardInput = true;
        psi.RedirectStandardOutput = true;
        psi.RedirectStandardError = true;
        psi.StandardOutputEncoding = Utf8;
        psi.StandardErrorEncoding = Utf8;
        Stopwatch reloj = Stopwatch.StartNew();
        int codigo;
        using (Process p = Process.Start(psi))
        {
            p.StandardInput.Close();
            Task<string> salidaTarea = p.StandardOutput.ReadToEndAsync();
            Task<string> errorTarea = p.StandardError.ReadToEndAsync();
            if (!p.WaitForExit(600000))
            {
                try { p.Kill(); } catch (Exception) { }
                texto = "tiempo agotado";
                codigo = 124;
            }
            else
            {
                p.WaitForExit();
                texto = salidaTarea.Result + errorTarea.Result;
                codigo = p.ExitCode;
            }
        }
        File.WriteAllText(Path.Combine(Dir, op + "-" + nombre + ".txt"),
            "$ " + comando + "\n" + texto + "\n[codigo " + codigo + ", " + reloj.ElapsedMilliseconds + " ms]\n", Utf8);
        resumen.Append(nombre).Append(": codigo ").Append(codigo).Append(" (").Append(reloj.ElapsedMilliseconds).Append(" ms)\n");
        return codigo;
    }

    private static int Fin(StringBuilder salida, string codigo, string detalle)
    {
        salida.Append("claude falso: ").Append(detalle).Append('\n');
        salida.Append("RESULTADO: ").Append(codigo).Append('\n');
        Escribir(salida.ToString());
        return 1;
    }

    private static string Dato(string prompt, string clave)
    {
        Match m = Regex.Match(prompt, "^- " + Regex.Escape(clave) + ": (.+?)\\r?$", RegexOptions.Multiline);
        if (!m.Success)
        {
            throw new InvalidOperationException("el prompt no trae el dato " + clave);
        }
        return m.Groups[1].Value.Trim();
    }

    // Comando literal de los pasos 4 y 5 del prompt, con el marcador <paquete>.
    private static string Comando(string prompt, string accion)
    {
        Match m = Regex.Match(prompt,
            "(\\S+ \"[^\"]+\" workflow " + accion + " <paquete> --vault \"[^\"]+\" --policy \"[^\"]+\")");
        if (!m.Success)
        {
            throw new InvalidOperationException("el prompt no trae el comando workflow " + accion);
        }
        return m.Groups[1].Value;
    }

    private static string Opcion(string[] args, string nombre)
    {
        for (int i = 0; i + 1 < args.Length; i++)
        {
            if (args[i] == nombre)
            {
                return args[i + 1];
            }
        }
        return null;
    }

    private static bool MismaRuta(string a, string b)
    {
        string x = a.Replace('/', '\\').TrimEnd('\\');
        string y = b.Replace('/', '\\').TrimEnd('\\');
        return string.Equals(x, y, StringComparison.OrdinalIgnoreCase);
    }

    private static string Recortar(string texto, int limite)
    {
        return texto.Length <= limite ? texto : texto.Substring(0, limite) + " [...]";
    }

    private static string LeerModo()
    {
        string archivo = Path.Combine(Dir, "modo.txt");
        return File.Exists(archivo) ? File.ReadAllText(archivo).Trim() : "ok";
    }

    private static void Lanzar(string argumentos)
    {
        var psi = new ProcessStartInfo(Process.GetCurrentProcess().MainModule.FileName, argumentos);
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        Process.Start(psi);
    }

    private static void Registrar(string[] args, string modo)
    {
        string cwd = Environment.CurrentDirectory;
        var sb = new StringBuilder("{");
        sb.Append("\"argv\":").Append(Lista(args));
        sb.Append(",\"linea\":").Append(J(Environment.CommandLine));
        sb.Append(",\"cwd\":").Append(J(cwd));
        sb.Append(",\"modo\":").Append(J(modo));
        sb.Append(",\"padre\":").Append(J(Padre()));
        sb.Append(",\"traspaso\":").Append(File.Exists(Path.Combine(cwd, ".claude-obsidian-agente.json")) ? "true" : "false");
        sb.Append(",\"stdin\":").Append(J(LeerEntrada()));
        var nombres = new List<string>();
        foreach (DictionaryEntry e in Environment.GetEnvironmentVariables())
        {
            nombres.Add((string)e.Key);
        }
        nombres.Sort(StringComparer.OrdinalIgnoreCase);
        sb.Append(",\"nombres\":").Append(Lista(nombres));
        sb.Append(",\"valores\":{");
        bool primero = true;
        foreach (string nombre in Visibles)
        {
            string valor = Environment.GetEnvironmentVariable(nombre);
            if (valor == null)
            {
                continue;
            }
            if (!primero)
            {
                sb.Append(',');
            }
            sb.Append(J(nombre)).Append(':').Append(J(valor));
            primero = false;
        }
        sb.Append("}}\n");
        File.AppendAllText(Path.Combine(Dir, "llamadas.jsonl"), sb.ToString(), Utf8);
    }

    // "eof:<n>" si la entrada estandar llego cerrada (lo que hace el envoltorio).
    private static string LeerEntrada()
    {
        if (!Console.IsInputRedirected)
        {
            return "consola";
        }
        Task<string> lectura = Task.Run(() => Console.In.ReadToEnd());
        return lectura.Wait(5000) ? "eof:" + lectura.Result.Length : "abierta";
    }

    private static string Padre()
    {
        try
        {
            int pid = Process.GetCurrentProcess().Id;
            using (var buscador = new ManagementObjectSearcher(
                "SELECT ParentProcessId FROM Win32_Process WHERE ProcessId=" + pid))
            {
                foreach (ManagementBaseObject o in buscador.Get())
                {
                    int ppid = Convert.ToInt32(o["ParentProcessId"]);
                    try
                    {
                        return Process.GetProcessById(ppid).ProcessName;
                    }
                    catch (Exception)
                    {
                        return "pid " + ppid;
                    }
                }
            }
        }
        catch (Exception e)
        {
            return "error: " + e.Message;
        }
        return "";
    }

    private static void Escribir(string texto)
    {
        byte[] bytes = Utf8.GetBytes(texto);
        Stream salida = Console.OpenStandardOutput();
        salida.Write(bytes, 0, bytes.Length);
        salida.Flush();
    }

    // Reglas de CommandLineToArgvW / MSVCRT.
    private static string Citar(string valor)
    {
        if (valor.Length > 0 && valor.IndexOfAny(new[] { ' ', '\t', '"' }) < 0)
        {
            return valor;
        }
        var sb = new StringBuilder("\"");
        int barras = 0;
        foreach (char c in valor)
        {
            if (c == '\\')
            {
                barras++;
                continue;
            }
            if (c == '"')
            {
                sb.Append('\\', barras * 2 + 1).Append('"');
            }
            else
            {
                sb.Append('\\', barras).Append(c);
            }
            barras = 0;
        }
        sb.Append('\\', barras * 2).Append('"');
        return sb.ToString();
    }

    private static string Lista(IEnumerable<string> valores)
    {
        var sb = new StringBuilder("[");
        bool primero = true;
        foreach (string v in valores)
        {
            if (!primero)
            {
                sb.Append(',');
            }
            sb.Append(J(v));
            primero = false;
        }
        return sb.Append(']').ToString();
    }

    private static string J(string s)
    {
        if (s == null)
        {
            return "null";
        }
        var sb = new StringBuilder("\"");
        foreach (char c in s)
        {
            switch (c)
            {
                case '"': sb.Append("\\\""); break;
                case '\\': sb.Append("\\\\"); break;
                case '\n': sb.Append("\\n"); break;
                case '\r': sb.Append("\\r"); break;
                case '\t': sb.Append("\\t"); break;
                default:
                    if (c < 0x20)
                    {
                        sb.Append("\\u").Append(((int)c).ToString("x4"));
                    }
                    else
                    {
                        sb.Append(c);
                    }
                    break;
            }
        }
        return sb.Append('"').ToString();
    }
}
