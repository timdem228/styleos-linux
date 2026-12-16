using System;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Text;

namespace StyleOS
{
    /// <summary>
    /// A per-device identifier the registry uses to ban a device, not just an account (so a
    /// banned account can't come straight back under a new name from the same machine).
    ///
    /// What is sent: a SHA-256 of a few hardware identifiers mixed with a StyleOS-specific
    /// tag. On Linux those are the DMI ids (/sys/class/dmi/id: product UUID, board and BIOS
    /// serial - readable on many distros without root) plus the machine-id; on Android
    /// (Termux) the build fingerprint and radio/boot serial via getprop. The hash can't be
    /// turned back into the serials, and is not the same value any other service would
    /// compute. It leaves the machine only for registry registration, login and publishing,
    /// and the user is told that before registering.
    ///
    /// Worth saying plainly: a hardware id is a speed bump, not a lock. A distro reinstall,
    /// a virtual machine or (on Android) a factory reset can change it. When none of the
    /// identifiers can be read a random id is generated once and kept in the StyleOS
    /// folder instead, which is even weaker - deleting that file gives a new device.
    /// </summary>
    public static class HardwareFingerprint
    {
        private const string Tag = "styleos-device-v1";
        private static string _cached;

        public static string Get()
        {
            if (_cached != null) return _cached;

            // The Linux build has no WMI/System.Management reference: on Linux the DMI ids and
            // machine-id are used, on Android (Termux) the build properties, anywhere else
            // (or if nothing is readable) the stored random fallback id below.
            string combined = string.Join("|",
                ReadFirstText("/sys/class/dmi/id/product_uuid"),
                ReadFirstText("/sys/class/dmi/id/board_serial"),
                ReadFirstText("/sys/class/dmi/id/product_serial"),
                ReadFirstText("/etc/machine-id", "/var/lib/dbus/machine-id"),
                GetProp("ro.build.fingerprint"), GetProp("ro.serialno"), GetProp("ro.boot.serialno"));

            if (string.IsNullOrWhiteSpace(combined.Replace("|", "")) || IsPlaceholder(combined))
                combined = "fallback|" + FallbackId();

            using var sha = SHA256.Create();
            byte[] hash = sha.ComputeHash(Encoding.UTF8.GetBytes(Tag + "|" + combined));
            var sb = new StringBuilder(hash.Length * 2);
            foreach (byte b in hash) sb.Append(b.ToString("x2"));
            _cached = sb.ToString();
            return _cached;
        }

        /// <summary>Many boards report "To Be Filled By O.E.M." / all zeros - not an identity.</summary>
        private static bool IsPlaceholder(string combined)
        {
            string lower = combined.ToLowerInvariant();
            if (lower.Contains("to be filled") && lower.Replace("to be filled by o.e.m.", "").Replace("|", "").Trim().Length < 4) return true;
            // All-zero UUIDs / serials are just as anonymous.
            string noPipes = lower.Replace("|", "").Trim();
            return noPipes.Length > 0 && noPipes.Replace("0", "").Trim().Length == 0;
        }

        private static string FallbackId()
        {
            string file = Path.Combine(Kernel.SysDir, "device_id.txt");
            try
            {
                if (File.Exists(file)) { string existing = File.ReadAllText(file).Trim(); if (existing.Length >= 16) return existing; }
                string id = Guid.NewGuid().ToString("N");
                Directory.CreateDirectory(Kernel.SysDir);
                File.WriteAllText(file, id);
                return id;
            }
            catch { return Guid.NewGuid().ToString("N"); }
        }

        /// <summary>First non-empty, non-placeholder value among the given files.</summary>
        private static string ReadFirstText(params string[] paths)
        {
            foreach (string path in paths)
            {
                try
                {
                    if (!File.Exists(path)) continue;
                    string value = File.ReadAllText(path).Trim();
                    if (value.Length > 0) return value;
                }
                catch { /* unreadable (permissions) - try the next one */ }
            }
            return "";
        }

        /// <summary>Android system property (Termux): /system/bin/getprop name. Empty off Android.</summary>
        private static string GetProp(string name)
        {
            try
            {
                if (!File.Exists("/system/bin/getprop")) return "";
                var psi = new ProcessStartInfo
                {
                    FileName = "/system/bin/getprop",
                    Arguments = name,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    UseShellExecute = false,
                    CreateNoWindow = true
                };
                using var process = Process.Start(psi);
                string value = process.StandardOutput.ReadToEnd().Trim();
                process.WaitForExit(2000);
                return value == "unknown" ? "" : value;
            }
            catch { return ""; }
        }
    }
}
