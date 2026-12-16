using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;

namespace StyleOS
{
    /// <summary>
    /// OS-level limits for a module's Python process. The Windows original puts the process
    /// into a Job Object (memory cap, kill-on-close, UI restrictions). This port does the
    /// Linux equivalent of the parts that have one:
    ///
    ///   - a per-process address-space cap via RLIMIT_AS, applied with prlimit(1) from
    ///     util-linux (best effort: no prlimit, no cap - the caller is told, so it never
    ///     pretends limits are in place when they are not)
    ///   - "die with StyleOS" via PR_SET_PDEATHSIG, set inside the module's own process by
    ///     the sandbox bootstrap (Resources/sitecustomize.py) before restrictions arm
    ///
    /// There is no Linux job-object equivalent for the Windows UI restrictions (clipboard,
    /// other windows, system parameters); console-only is enforced by the audit-hook sandbox
    /// in styleos.py, which blocks GUI toolkits at import. It deliberately does NOT claim to
    /// stop a module from drawing its own window through native code - that needs `process`.
    ///
    /// Failing to set this up never prevents a module from running.
    /// </summary>
    internal sealed class ProcessJail : IDisposable
    {
        private Process _process;

        private ProcessJail(Process process) { _process = process; }

        /// <summary>Where prlimit(1) is looked up, once.</summary>
        private static string _prlimit;

        /// <summary>Returns a jail holding the process, or null with <paramref name="problem"/> set.</summary>
        public static ProcessJail TryAttach(Process process, int memoryMb, out string problem)
        {
            problem = null;

            if (RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
            {
                // The Windows build (styleos-) uses a Job Object; this Linux port never runs there.
                problem = "OS-level limits are not available on this platform";
                return null;
            }

            try
            {
                string prlimit = FindPrlimit();
                if (prlimit == null)
                {
                    problem = "prlimit(1) not found (util-linux)";
                    return null;
                }

                long bytes = (long)memoryMb * 1024L * 1024L;
                var psi = new ProcessStartInfo
                {
                    FileName = prlimit,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    UseShellExecute = false,
                    CreateNoWindow = true
                };
                psi.ArgumentList.Add("--pid");
                psi.ArgumentList.Add(process.Id.ToString());
                psi.ArgumentList.Add($"--as={bytes}");

                using var setter = Process.Start(psi);
                string err = setter.StandardError.ReadToEnd();
                using var cts = new System.Threading.CancellationTokenSource(TimeSpan.FromSeconds(5));
                try { setter.WaitForExitAsync(cts.Token).GetAwaiter().GetResult(); }
                catch (OperationCanceledException) { try { setter.Kill(true); } catch { } }

                if (setter.ExitCode != 0)
                {
                    problem = $"prlimit could not set the memory cap ({err.Trim()})";
                    return null;
                }

                return new ProcessJail(process);
            }
            catch (Exception ex)
            {
                problem = ex.Message;
                return null;
            }
        }

        private static string FindPrlimit()
        {
            if (_prlimit != null) return _prlimit.Length == 0 ? null : _prlimit;

            // On Termux, util-linux lives under $PREFIX (e.g. /data/data/com.termux/files/usr/bin).
            string[] candidates =
            {
                Path.Combine(Environment.GetEnvironmentVariable("PREFIX") ?? "/nonexistent", "bin", "prlimit"),
                "/usr/bin/prlimit", "/bin/prlimit", "/usr/sbin/prlimit", "/sbin/prlimit"
            };

            foreach (string candidate in candidates)
            {
                try { if (File.Exists(candidate) && IsExecutable(candidate)) { _prlimit = candidate; return _prlimit; } }
                catch { }
            }

            // Last resort: whatever PATH says (works for /usr/local/bin and custom prefixes).
            string path = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (string dir in path.Split(Path.PathSeparator))
            {
                try
                {
                    string candidate = Path.Combine(dir.Trim(), "prlimit");
                    if (File.Exists(candidate) && IsExecutable(candidate)) { _prlimit = candidate; return _prlimit; }
                }
                catch { }
            }

            _prlimit = "";
            return null;
        }

        private static bool IsExecutable(string file)
        {
            try
            {
                var mode = File.GetUnixFileMode(file);
                return mode.HasFlag(System.IO.UnixFileMode.UserExecute)
                    || mode.HasFlag(System.IO.UnixFileMode.GroupExecute)
                    || mode.HasFlag(System.IO.UnixFileMode.OtherExecute);
            }
            catch { return false; }
        }

        /// <summary>
        /// On Windows closing the job handle is what kills the process. Here the limits stay
        /// with the process; by the time Run() finishes, the module has exited or was killed
        /// by the timeout / by PDEATHSIG when StyleOS goes down.
        /// </summary>
        public void Dispose()
        {
            _process = null;
        }
    }
}
