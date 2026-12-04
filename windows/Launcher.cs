using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;

// Windows passes one command line to CreateProcess; preserve spaces, quotes and trailing slashes.
internal class Launcher
{
    private static string Quote(string value)
    {
        var result = new StringBuilder("\"");
        int slashes = 0;
        foreach (char ch in value)
        {
            if (ch == '\\') { slashes++; continue; }
            if (ch == '"') { result.Append('\\', slashes * 2 + 1); }
            else { result.Append('\\', slashes); }
            result.Append(ch);
            slashes = 0;
        }
        return result.Append('\\', slashes * 2).Append('"').ToString();
    }

    private static int Main(string[] args)
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        string components = Path.Combine(root, "components");
        bool doctor = args.Length == 1 && args[0] == "doctor";
        if (!doctor && !Directory.Exists(Path.Combine(components, "site")))
        {
            Console.Error.WriteLine("Run setup.cmd first.");
            return 1;
        }
        var start = new ProcessStartInfo(Path.Combine(root, "runtime", "python.exe"));
        start.UseShellExecute = false;
        start.Arguments = "-X utf8 " + (doctor ? Quote(Path.Combine(root, "doctor.py"))
            : "-m cli.main " + string.Join(" ", args.Select(Quote)));
        start.EnvironmentVariables["DUANJU_FFMPEG"] = Path.Combine(components, "ffmpeg.exe");
        start.EnvironmentVariables["DUANJU_FFPROBE"] = Path.Combine(components, "ffprobe.exe");
        start.EnvironmentVariables["DUANJU_ASR_MODEL"] = Path.Combine(components, "asr");
        using (var process = Process.Start(start))
        {
            process.WaitForExit();
            return process.ExitCode;
        }
    }
}
