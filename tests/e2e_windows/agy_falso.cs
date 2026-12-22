// Sustituye únicamente al modelo de Google en el recorrido Windows -> WSL -> Windows.
using System;
using System.Text;

class AgyFalso
{
    static int Main(string[] args)
    {
        Console.InputEncoding = new UTF8Encoding(false);
        Console.OutputEncoding = new UTF8Encoding(false);
        string opciones = String.Join(" ", args);
        string entrada = Console.In.ReadToEnd();
        if (Environment.GetEnvironmentVariable("CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR") != "1"
            || Environment.GetEnvironmentVariable("CLAUDE_OBSIDIAN_VAULT") != null
            || !opciones.Contains("--input-format stream-json")
            || !opciones.Contains("--output-format stream-json")
            || !opciones.Contains("\"command(*)\"")
            || !opciones.Contains("\"write_file(*)\"")
            || opciones.Contains("ñandú") || !entrada.Contains("ñandú")
            || entrada.Contains("NO_EXPORTAR") || entrada.Contains("secreto123")
            || !entrada.Contains("REDACTADO"))
        {
            return 42;
        }
        Console.WriteLine(@"{""event"":""result"",""result"":{""status"":""SUCCESS"",""structured_output"":{""notas"":[{""tipo"":""concept"",""titulo"":""Calendario de entregas"",""texto"":""Usaremos el calendario del equipo."",""evidencia"":""Usaremos el calendario del equipo""}]}}}");
        return 0;
    }
}
