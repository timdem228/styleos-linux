#!/usr/bin/env python3
"""Port styleos- 1.1.8 into the StyleOS Linux port, verify, and release.

Runs in the linux-ci 'port' step, on a fresh checkout of main:

  1. Idempotency: if Core/Kernel.cs is already 1.1.8, skip the port part. If the
     v1.1.8 release also exists with its assets, exit 0. Otherwise continue.
  2. Fetch tag 1.1.8 from timdem228/styleos- (public).
  3. Build a synthetic commit: the 1.1.8 tree with README.md and .github taken from
     the original import commit (e664c32), parented on that import commit - so a
     normal `git merge` into main is a real 3-way merge against the same base the
     Linux port was made from.
  4. Resolve the five conflicts (that is this file) and apply the Linux/Termux
     adaptations: HardwareFingerprint from DMI/machine-id/getprop instead of WMI,
     ProcessJail as RLIMIT_AS via prlimit plus PR_SET_PDEATHSIG in sitecustomize,
     pip --target site-packages, ImageSharp csproj, whatsnew.txt, README, smoke tests.
  5. Install the .NET 8 SDK if needed, publish portable + linux-x64 + linux-arm64,
     run tests/smoke.sh. Anything red -> exit 1, nothing is pushed anywhere.
  6. Commit (removing this port/ folder, like the first port did), push to main,
     tag v1.1.8, and create the GitHub release with the three tarballs +
     SHA256SUMS.txt + whatsnew.txt as assets.

The API token is read from the credential actions/checkout persisted in .git/config
(same job, same repo; it is never printed or written anywhere).
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request

WIN_REPO_URL = "https://github.com/timdem228/styleos-.git"
IMPORT_COMMIT = "e664c32ed5a1451e2ca98839c7cbca18eb5b96aa"   # import of styleos- @1.1.7
WIN_TAG = "1.1.8"
LOCAL_WIN_TAG = "win-1.1.8"
VERSION = "1.1.8"
TAG = "v" + VERSION
RELEASE_NAME = "1.1.8"
API_BASE = "https://api.github.com/repos/timdem228/styleos-linux"
EXPECTED_CONFLICTS = {
    "Apps/BugReportEditor.cs", "Apps/NanoEditor.cs", "Update/PythonModules.cs",
    "Update/UpdateSystem.cs", "styleos.csproj",
    # these three are pushed to main ahead of this script (already in their final
    # Linux form), so the merge sees both sides changed them - ours wins:
    "Registry/HardwareFingerprint.cs", "Update/ProcessJail.cs",
    "Resources/sitecustomize.py",
}
PORT_COMMIT_MESSAGE = ("port: 1.1.8 - module registry, enforced Python sandbox "
                       "(audit hook + RLIMIT_AS/PDEATHSIG), settings command, nano "
                       "undo/replace/highlighting (Linux + Termux)")

LOCAL_MODE = "--local" in sys.argv or os.environ.get("STYLEOS_PORT_LOCAL") == "1"


def sh(*args, **kw):
    cwd = kw.pop("cwd", None)
    check = kw.pop("check", True)
    proc = subprocess.run(list(args), cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True)
    if check and proc.returncode != 0:
        print("$ " + " ".join(args))
        print(proc.stdout)
        raise SystemExit("command failed: %s" % " ".join(args))
    return proc


def sh_out(*args, **kw):
    return sh(*args, **kw).stdout.strip()


def git(*args, **kw):
    return sh("git", *args, **kw)


def git_out(*args, **kw):
    return sh_out("git", *args, **kw)


def read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def write(path, content):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def replace_exact(text, old, new, what):
    if old not in text:
        raise SystemExit("patch does not apply (%s): expected text not found" % what)
    return text.replace(old, new, 1)


# ---------------------------------------------------------------------------
# Conflict-block helpers. The merge leaves blocks of
#   <<<<<<< HEAD  ...  =======  ...  >>>>>>> win-118
# conflict_blocks() parses them; resolutions below pick or combine per conflict.
# ---------------------------------------------------------------------------

def conflict_blocks(text):
    """Parse '<<<<<<< HEAD / ======= / >>>>>>> win-118' blocks, line-based so an empty
    side (both files added different content, base had none) is handled correctly.
    Returns [(start_line, end_line, head_text, win_text), ...] - line indexes inclusive,
    the marker lines themselves excluded from head/win."""
    lines = text.split("\n")
    blocks = []
    current = None
    for index, line in enumerate(lines):
        if line == "<<<<<<< HEAD" and current is None:
            current = {"start": index, "head": [], "win": None}
        elif line == "=======" and current is not None and current["win"] is None:
            current["win"] = []
        elif line == ">>>>>>> win-118" and current is not None:
            blocks.append((current["start"], index,
                           "\n".join(current["head"]), "\n".join(current["win"] or [])))
            current = None
        elif current is not None:
            if current["win"] is None:
                current["head"].append(line)
            else:
                current["win"].append(line)
    if current is not None:
        raise SystemExit("unterminated conflict block in file")
    if "<<<<<<< HEAD" in text.replace("<<<<<<< HEAD\n", ""):
        pass  # any leftover opener would have been caught above
    return blocks


def apply_block(text, block, replacement):
    """Replace one conflict block (marker lines included) with the given text."""
    start, end, _head, _win = block
    lines = text.split("\n")
    lines[start:end + 1] = replacement.split("\n") if replacement != "" else []
    return "\n".join(lines)


def keep_ours(path):
    """Resolve a whole conflicted file by taking our side of every conflict block."""
    text = read(path)
    blocks = conflict_blocks(text)
    if not blocks:
        raise SystemExit("keep_ours: no conflict blocks in %s" % path)
    for block in reversed(blocks):
        text = apply_block(text, block, block[2])
    if "<<<<<<< HEAD" in text or ">>>>>>> win-118" in text:
        raise SystemExit("keep_ours: markers left in %s" % path)
    write(path, text)


def resolve_nth(text, index, resolution):
    blocks = conflict_blocks(text)
    if len(blocks) <= index:
        raise SystemExit("conflict %d not found (file has %d)" % (index, len(blocks)))
    block = blocks[index]
    return apply_block(text, block, resolution(block[2], block[3]))


# ---------------------------------------------------------------------------
# The five conflict resolutions (exactly the ones verified on a local build:
# 116/116 smoke tests, sandbox selftest 27/27)
# ---------------------------------------------------------------------------

def resolve_bugreport():
    path = "Apps/BugReportEditor.cs"
    text = read(path)

    def c0(head, win):
        return ('        private static readonly string[] Help = '
                '{ "^S/^O Send    ^X Cancel    ^Z Undo    ^Y Redo    Arrows Move" };')

    def c1(head, win):
        return ('                if (key.Modifiers.HasFlag(ConsoleModifiers.Control) '
                '&& key.Key == ConsoleKey.Z) { editor.Undo(); continue; }\n'
                '                if (key.Modifiers.HasFlag(ConsoleModifiers.Control) '
                '&& key.Key == ConsoleKey.Y) { editor.Redo(); continue; }\n'
                '\n'
                '                if (key.Modifiers.HasFlag(ConsoleModifiers.Control) '
                '&& (key.Key == ConsoleKey.S || key.Key == ConsoleKey.O))')

    # resolve from the last conflict to the first: each resolution removes a block,
    # so the indices of the remaining blocks would shift otherwise
    text = resolve_nth(text, 1, c1)
    text = resolve_nth(text, 0, c0)
    write(path, text)


def resolve_nano():
    path = "Apps/NanoEditor.cs"
    text = read(path)

    def c0(head, win):
        return ('            "^O/^S Save   ^X Exit   ^W Find   ^R Replace   ^G Go To Line",\n'
                '            "^K Cut    ^U Paste  ^Z/Alt+U Undo   ^Y/Alt+E Redo   Tab Indent"')

    text = resolve_nth(text, 0, c0)
    write(path, text)


def resolve_updatesystem():
    path = "Update/UpdateSystem.cs"
    text = read(path)

    def c0(head, win):
        return ('            // Random names (1.1.8), and the archive never touches the disk: '
                'it is unpacked\n'
                '            // straight from the bytes that were just verified, so nothing '
                'can swap the file in between.\n'
                '            string extractPath = Path.Combine(Path.GetTempPath(), '
                '"styleos_update_" + Guid.NewGuid().ToString("N"));')

    def c1(head, win):
        return ('                Console.WriteLine($":: Downloaded {PathUtil.HumanSize(data.Length)}, '
                'extracting...");\n'
                '\n'
                '                Directory.CreateDirectory(extractPath);\n'
                '                ExtractArchive(data, release.ArchiveFileName, extractPath);')

    text = resolve_nth(text, 2, lambda head, win: head)   # keep the Linux updater side
    text = resolve_nth(text, 1, c1)
    text = resolve_nth(text, 0, c0)
    text = replace_exact(text,
        "try { Directory.Delete(work, true); } catch { }",
        "try { Directory.Delete(extractPath, true); } catch { }",
        "UpdateSystem work->extractPath")
    text = replace_exact(text,
        """        private static void ExtractArchive(string archive, string destination)
        {
            string lower = archive.ToLowerInvariant();
            if (lower.EndsWith(".zip")) { ZipFile.ExtractToDirectory(archive, destination, true); return; }

            using var file = File.OpenRead(archive);
            using Stream stream = lower.EndsWith(".gz") || lower.EndsWith(".tgz")
                ? new GZipStream(file, CompressionMode.Decompress)
                : file;
            TarFile.ExtractToDirectory(stream, destination, true);
        }""",
        """        /// <summary>
        /// Unpacks the downloaded archive straight from memory (1.1.8): it never exists as a
        /// file on disk, so nothing can be swapped in between verification and extraction.
        /// </summary>
        private static void ExtractArchive(byte[] data, string archiveName, string destination)
        {
            string lower = (archiveName ?? "").ToLowerInvariant();
            if (lower.EndsWith(".zip")) { ZipFile.ExtractToDirectory(new MemoryStream(data), destination, true); return; }

            using Stream raw = new MemoryStream(data);
            using Stream stream = lower.EndsWith(".gz") || lower.EndsWith(".tgz")
                ? new GZipStream(raw, CompressionMode.Decompress)
                : raw;
            TarFile.ExtractToDirectory(stream, destination, true);
        }""",
        "UpdateSystem ExtractArchive bytes")
    write(path, text)


def resolve_pythonmodules():
    path = "Update/PythonModules.cs"
    text = read(path)

    def c0(head, win):
        return ('        /// <summary>pip installs module dependencies here (pip --target): never '
                'into the system\n'
                '        /// Python, which Debian/Ubuntu/Fedora refuse anyway (PEP 668 '
                '"externally managed").</summary>\n'
                '        public static readonly string SitePackagesDir = '
                'Path.Combine(Kernel.SysDir, "pylib", "site-packages");\n'
                '\n'
                '        private static readonly JsonSerializerOptions ManifestOptions = '
                'new JsonSerializerOptions\n'
                '        {\n'
                '            PropertyNameCaseInsensitive = true,\n'
                '            ReadCommentHandling = JsonCommentHandling.Skip,\n'
                '            AllowTrailingCommas = true\n'
                '        };\n'
                '\n'
                '        // ---- "modules install modules" - one-time bootstrap ----------------')

    def c1(head, win):
        return ('                Console.WriteLine("installing...");\n'
                '\n'
                '                // Wheels only: an sdist runs arbitrary build code during '
                'install, outside any\n'
                '                // sandbox. A wheel only runs when the module imports it - '
                'inside the sandbox.\n'
                '                // (--target keeps it out of the system Python, which is '
                'PEP 668 "externally managed".)\n'
                '                var pip = await RunCapture(python, "-m", "pip", "install", '
                '"--disable-pip-version-check",\n'
                '                    "--no-input", "--no-warn-script-location", '
                '"--only-binary=:all:",\n'
                '                    "--target", SitePackagesDir, requirement);\n'
                '                if (pip.Exit != 0)')

    def c2(head, win):
        return ('            // 1.1.8: the module gets a scrubbed environment (no tokens, no '
                'GITHUB_TOKEN, no\n'
                '            // cloud keys) - only the allow-list below survives, plus the '
                'STYLEOS_* sandbox vars.\n'
                '            ' + win)

    def c3(head, win):
        # head = InstallHint ... + a "helpers" header; win = selftest header ... SelfTest ...
        # + helpers header. Keep InstallHint, drop head's header, keep all of win.
        head_body = head[:head.rindex("        // ---- helpers")]
        return head_body + win

    def c4(head, win):
        return win

    text = resolve_nth(text, 4, c4)
    text = resolve_nth(text, 3, c3)
    text = resolve_nth(text, 2, c2)
    text = resolve_nth(text, 1, c1)
    text = resolve_nth(text, 0, c0)

    text = replace_exact(text,
        '            psi.Environment["PYTHONPATH"] = PyLibDir;',
        '''            // PyLibDir holds the sandbox (styleos.py / sitecustomize.py), SitePackagesDir
            // holds everything pip --target installed - both Linux-port specifics.
            psi.Environment["PYTHONPATH"] = PyLibDir + Path.PathSeparator + SitePackagesDir;''',
        "PythonModules PYTHONPATH")
    text = replace_exact(text,
        '"LANG", "LANGUAGE", "TZ", "TERM", "COLORTERM"',
        '"LANG", "LANGUAGE", "TZ", "TERM", "COLORTERM", "PREFIX", "ANDROID_DATA"',
        "PythonModules allow-list")
    text = replace_exact(text,
        """                using var jail = ProcessJail.TryAttach(process, memoryMb, out string jailProblem);
                if (jail != null)
                {
                    if (verbose) Console.WriteLine($"[sandbox] OS limits: job object active ({memoryMb} MB per process, kill-on-close, UI restrictions)");
                }
                else if (verbose || Kernel.IsWindows)
                {
                    Console.ForegroundColor = ConsoleColor.Yellow;
                    Console.WriteLine($"[sandbox] OS-level limits are not active: {jailProblem}. The Python sandbox still applies.");
                    ConfigManager.ApplyTheme(false);
                    SystemLogger.Log("PYMOD", $"Job object unavailable for {name}: {jailProblem}");
                }""",
        """                using var jail = ProcessJail.TryAttach(process, memoryMb, out string jailProblem);
                if (jail != null)
                {
                    if (verbose) Console.WriteLine($"[sandbox] OS limits: RLIMIT_AS active ({memoryMb} MB address space; the process also dies with StyleOS via PR_SET_PDEATHSIG)");
                }
                else
                {
                    Console.ForegroundColor = ConsoleColor.Yellow;
                    Console.WriteLine($"[sandbox] OS-level limits are not active: {jailProblem}. The Python sandbox still applies.");
                    ConfigManager.ApplyTheme(false);
                    SystemLogger.Log("PYMOD", $"OS limits unavailable for {name}: {jailProblem}");
                }""",
        "PythonModules jail message")
    text = replace_exact(text,
        """            foreach (var a in args) psi.ArgumentList.Add(a);

            try
            {""",
        """            foreach (var a in args) psi.ArgumentList.Add(a);

            // pip show / pip install must see what earlier installs put in SitePackagesDir
            // (the Linux port installs with pip --target instead of into the system Python).
            psi.Environment["PYTHONPATH"] = SitePackagesDir;
            psi.Environment["PIP_DISABLE_PIP_VERSION_CHECK"] = "1";

            try
            {""",
        "PythonModules RunCapture env")
    text = replace_exact(text,
        """    /// hook sandbox (Resources/styleos.py), a timeout, and on Windows a job object with a
    /// memory cap. It is not a perfect sandbox - see the notes in styleos.py.""",
        """    /// hook sandbox (Resources/styleos.py), a timeout, and OS-level limits: a job object on
    /// Windows, RLIMIT_AS + PR_SET_PDEATHSIG on Linux/Termux (see ProcessJail.cs).
    /// It is not a perfect sandbox - see the notes in styleos.py.""",
        "PythonModules doc comment")
    write(path, text)


# ---------------------------------------------------------------------------
# Full rewrites: the Linux/Termux versions of the new 1.1.8 files
# ---------------------------------------------------------------------------

CSPROJ = """<Project Sdk="Microsoft.NET.Sdk">

  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net8.0</TargetFramework>
    <ImplicitUsings>disable</ImplicitUsings>
    <Nullable>disable</Nullable>
    <AssemblyName>StyleOS</AssemblyName>
    <RootNamespace>StyleOS</RootNamespace>
    <Version>1.1.8</Version>
    <InvariantGlobalization>false</InvariantGlobalization>
    <SatelliteResourceLanguages>en</SatelliteResourceLanguages>
  </PropertyGroup>

  <ItemGroup>
    <EmbeddedResource Include="Resources/*.py" LogicalName="%(Filename)%(Extension)" />
  </ItemGroup>

  <ItemGroup>
    <!-- System.Drawing.Common is Windows-only since .NET 7 and System.Management is WMI:
         the Linux build uses ImageSharp for the splash image and /proc + /sys for hardware info. -->
    <PackageReference Include="SixLabors.ImageSharp" Version="3.1.12" />
  </ItemGroup>

</Project>
"""

# ---------------------------------------------------------------------------
# whatsnew.txt: the 1.1.8 release notes for the Linux/Termux build
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Small post-merge patches
# ---------------------------------------------------------------------------

def patch_styleos_py():
    path = "Resources/styleos.py"
    text = read(path)
    text = replace_exact(text,
        """so a module can still probe which paths exist. StyleOS adds OS-level limits on top
(job object: memory cap, kill-on-close, UI restrictions) where the platform allows it.
\"\"\"""",
        """so a module can still probe which paths exist. StyleOS adds OS-level limits on top
(a job object on Windows; RLIMIT_AS + PR_SET_PDEATHSIG on Linux and Termux) where
the platform allows it.
\"\"\"""",
        "styleos.py docstring")
    write(path, text)


def patch_modulerules():
    path = "Update/ModuleRules.cs"
    text = read(path)
    text = replace_exact(text,
        'case "filesystem": return "reading AND writing any file your account can reach (and the registry)";',
        'case "filesystem": return "reading AND writing any file your account can reach";',
        "ModuleRules filesystem description")
    write(path, text)


def patch_smoke():
    path = "tests/smoke.sh"
    text = read(path)
    text = replace_exact(text,
        'if [[ "$out" == *"1.1.7"* ]]; then report "--version" 0',
        'if [[ "$out" == *"1.1.8"* ]]; then report "--version" 0',
        "smoke --version")
    text = replace_exact(text,
        """t  "version"            "Style OS 1.1.7"     'version'""",
        """t  "version"            "Style OS 1.1.8"     'version'""",
        "smoke version")
    text = replace_exact(text,
        """t  "module install + run"    "hi from root 1.1.7" 'module install mod_hello; module run hello'""",
        """t  "module install + run"    "hi from root 1.1.8" 'module install mod_hello; module run hello'""",
        "smoke module run")
    text = replace_exact(text,
        """t  "module remove"           "removed"        'module remove hello'
""",
        """t  "module remove"           "removed"        'module remove hello'
t  "module selftest"          "self-test passed" 'module selftest'

# ---- 1.1.8: settings command
t  "settings list"           "boot-animation" 'settings list'
t  "settings set + read"     "boot-speed      fast" 'settings boot-speed fast; settings list'
t  "settings reset"          "boot-speed      normal" 'settings reset boot-speed; settings list'
t  "settings theme"          "theme           matrix" 'settings theme matrix; settings list'
t  "settings bad value"      "expected one of: fast, normal, slow" 'settings boot-speed warp9'
""",
        "smoke new tests")
    write(path, text)


def patch_readme():
    path = "README.md"
    text = read(path)
    text = replace_exact(text,
        """*   `whatsnew` / `whatsnew <version>` - show what changed in a version, straight from its GitHub release
*   `modules` / `lsmod` - see what's "loaded" under the hood (module name, size, what depends on it)
*   `bugreport` - if the system crashes or acts weird, use this to send me logs
*   `calc` - do some quick math
*   `theme` - change the colors if you don't like the green/blue look
""",
        """*   `whatsnew` / `whatsnew <version>` - show what changed in a version, straight from its GitHub release
*   `settings` - boot behaviour, theme, update channel, registry address: `settings` opens a menu (arrows, Enter, `R` resets one, Esc leaves), or `settings <setting> <value>` / `settings list` / `settings reset [setting|all]`
*   `modules` / `lsmod` - see what's "loaded" under the hood (module name, size, what depends on it)
*   `bugreport` - if the system crashes or acts weird, use this to send me logs
*   `calc` - do some quick math
*   `theme` - change the colors if you don't like the green/blue look
*   `nano` - the editor understands undo/redo (`Ctrl+Z`/`Ctrl+Y`, or `Alt+U`/`Alt+E`), find & replace (`Ctrl+W`/`Ctrl+R`), syntax highlighting for Python, C# and JSON, and auto-indent
""",
        "README command list")
    text = replace_exact(text,
        """A module's `setup.module` can also ask for permissions it needs beyond that - `network` for sockets/http, `process` for spawning other programs, `filesystem` for reaching outside its own data folder. `module install` shows you exactly what's being asked for before installing anything. Every module also gets killed if it runs longer than 60 seconds (or whatever `timeout_seconds` says), so a hung script can't hang the shell. None of this is a full sandbox - it's there to catch accidents and casual misuse, not a deliberately malicious script that's trying to get around it.

### **Signed updates**""",
        """A module's `setup.module` can also ask for permissions it needs beyond that - `network` for sockets/http, `process` for spawning other programs and native code, `filesystem` for reaching outside its own data folder. `module install` shows you exactly what's being asked for before installing anything. Every module also gets killed if it runs longer than 60 seconds (or whatever `timeout_seconds` says), so a hung script can't hang the shell.

**The permissions are actually enforced.** A module runs under a PEP 578 audit hook that is installed before its first line runs, below the import system: it can read Python itself, its own folder and its data folder, write only to the data folder, and needs `network` / `process` / `filesystem` for anything beyond that. It runs with a scrubbed environment (no tokens or cloud keys from your shell), pip dependencies are installed as wheels only, and on Linux the process gets an address-space cap (RLIMIT_AS via `prlimit`, `memory_mb` in `setup.module`, default 1024 MB) and dies with StyleOS (PR_SET_PDEATHSIG) - on Termux, install util-linux for the memory cap. Honest limits, same as on Windows: this is a strong seatbelt, not a vault, and `os.stat()` isn't audited, so a module can still probe which paths exist.

Check all of this on *your* machine and Python with:

```
module selftest
```

It installs a throw-away module with no permissions that tries to get out (read `/etc/passwd`, write next to itself, spawn a process, open a socket, import tkinter, tamper with the sandbox...) and reports what held.

### **The module registry (1.1.8)**
Modules can be shared: `module search <text>`, `module info <name>`, `module install <name>` (or `name@1.2.0`), `module update [name]` for everything you got from the registry. Publishing needs an account (`module reg`, then `module push [path]`); reading is open. A hashed device id (SHA-256 of DMI/machine-id on Linux, build properties on Android - it can't be turned back into them) is sent when you register, log in and publish; `module reg` tells you and asks first. What you download is checked (HTTPS only, SHA-256 from the server, archive inspected before unpacking, same permission approval as a local folder) and what you publish is checked (registry modules are pure Python, no secrets like `.env` / `id_rsa` in the upload).

### **Signed updates**""",
        "README modules section")
    write(path, text)


# ---------------------------------------------------------------------------
# The port itself: 3-way merge of 1.1.8 onto the Linux tree
# ---------------------------------------------------------------------------

def fetch_upstream():
    have = git("rev-parse", "-q", "--verify", "refs/tags/" + LOCAL_WIN_TAG, check=False)
    if have.returncode == 0:
        print("upstream tag %s already fetched" % LOCAL_WIN_TAG)
        return
    git("fetch", WIN_REPO_URL, "refs/tags/%s:refs/tags/%s" % (WIN_TAG, LOCAL_WIN_TAG))
    print("fetched styleos- tag %s as %s" % (WIN_TAG, LOCAL_WIN_TAG))


def synthetic_upstream_commit():
    """A commit whose tree is the 1.1.8 sources, with README.md and .github from the
    original import commit (so the merge keeps the Linux README and CI), parented on
    that import commit - giving `git merge` the exact base the port was made from.
    The branch it is left on is called win-118, so the conflict markers say
    '>>>>>>> win-118' exactly like the resolutions below expect."""
    win_dir = tempfile.mkdtemp(prefix="styleos-win-")
    base_dir = tempfile.mkdtemp(prefix="styleos-base-")
    wt = tempfile.mkdtemp(prefix="styleos-x-")

    # full 1.1.8 tree
    git("archive", "--format=tar", "-o", os.path.join(win_dir, "tree.tar"), LOCAL_WIN_TAG)
    with tarfile.open(os.path.join(win_dir, "tree.tar")) as tar:
        tar.extractall(win_dir)
    os.unlink(os.path.join(win_dir, "tree.tar"))

    # base README + .github only
    git("archive", "--format=tar", "-o", os.path.join(base_dir, "tree.tar"),
        IMPORT_COMMIT, "--", "README.md", ".github")
    with tarfile.open(os.path.join(base_dir, "tree.tar")) as tar:
        tar.extractall(base_dir)
    os.unlink(os.path.join(base_dir, "tree.tar"))

    # a worktree at the import commit, wiped and filled with: 1.1.8 sources + base README/.github
    git("worktree", "add", "--detach", wt, IMPORT_COMMIT)
    try:
        for entry in os.listdir(wt):
            if entry == ".git":
                continue
            full = os.path.join(wt, entry)
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full)
            else:
                os.unlink(full)
        for root, _, files in os.walk(win_dir):
            rel = os.path.relpath(root, win_dir)
            dest_dir = wt if rel == "." else os.path.join(wt, rel)
            os.makedirs(dest_dir, exist_ok=True)
            for name in files:
                shutil.copy2(os.path.join(root, name), os.path.join(dest_dir, name))
        shutil.rmtree(os.path.join(wt, ".github"), ignore_errors=True)
        os.unlink(os.path.join(wt, "README.md"))
        for root, _, files in os.walk(base_dir):
            rel = os.path.relpath(root, base_dir)
            dest_dir = wt if rel == "." else os.path.join(wt, rel)
            os.makedirs(dest_dir, exist_ok=True)
            for name in files:
                shutil.copy2(os.path.join(root, name), os.path.join(dest_dir, name))

        # sanity: no Windows CI files in the synthetic tree, README is the import one
        listed = git_out("-C", wt, "ls-files").splitlines()
        bad = [f for f in listed if f.startswith(".github/") and "import" not in f]
        if bad:
            raise SystemExit("synthetic tree unexpectedly contains: %s" % bad)

        git("-C", wt, "add", "-A")
        git("-C", wt, "-c", "user.name=styleos-bot",
            "-c", "user.email=styleos-bot@users.noreply.github.com",
            "commit", "-q", "-m", "styleos- 1.1.8 sources (Windows original)")
        return git_out("-C", wt, "rev-parse", "HEAD")
    finally:
        git("worktree", "remove", "--force", wt, check=False)
        shutil.rmtree(win_dir, ignore_errors=True)
        shutil.rmtree(base_dir, ignore_errors=True)


def do_port():
    fetch_upstream()
    upstream = synthetic_upstream_commit()
    # Merge by branch name: the conflict markers then read '>>>>>>> win-118',
    # exactly what the resolvers above are written for.
    git("branch", "-f", "win-118", upstream)
    print("synthetic upstream commit: %s (branch win-118)" % upstream)

    proc = git("merge", "--no-edit", "win-118", check=False)
    if proc.returncode == 0:
        raise SystemExit("merge completed without conflicts - unexpected, please check by hand")
    conflicted = set(git_out("diff", "--name-only", "--diff-filter=U").splitlines())
    if conflicted != EXPECTED_CONFLICTS:
        raise SystemExit("unexpected conflict set: %s" % sorted(conflicted))
    print("conflicts (expected): %s" % sorted(conflicted))

    resolve_bugreport()
    resolve_nano()
    resolve_updatesystem()
    resolve_pythonmodules()
    write("styleos.csproj", CSPROJ)                 # resolves the csproj conflict
    # HardwareFingerprint / ProcessJail / sitecustomize arrive on main already in
    # their final Linux form (pushed before this script); the merge conflicts on
    # them because 1.1.8 rewrote the Windows side too - keep ours.
    keep_ours("Registry/HardwareFingerprint.cs")
    keep_ours("Update/ProcessJail.cs")
    keep_ours("Resources/sitecustomize.py")
    patch_styleos_py()
    patch_modulerules()
    patch_smoke()
    patch_readme()
    # whatsnew.txt is already on main as well; the merge keeps it (ours only)

    # ---- sanity checks before anything is built -------------------------
    for marker in ("<<<<<<<", ">>>>>>>"):
        for root, _, files in os.walk("."):
            if root.startswith("./.git") or root.startswith("./out") or root.startswith("./port"):
                continue
            for name in files:
                if name.endswith((".cs", ".py", ".sh", ".csproj", ".md", ".yml", ".txt")):
                    path = os.path.join(root, name)
                    if marker in read(path):
                        raise SystemExit("conflict marker %s left in %s" % (marker, path))
    kernel = read("Core/Kernel.cs")
    if 'public const string Version = "1.1.8"' not in kernel:
        raise SystemExit("Kernel.cs did not pick up the 1.1.8 version")
    for needed in ("Apps/SyntaxHighlighter.cs", "Commands/SettingsCommands.cs",
                   "Update/ModuleRules.cs", "Update/ProcessJail.cs",
                   "Resources/styleos.py", "Resources/sitecustomize.py",
                   "Resources/selftest.py", "whatsnew.txt"):
        if not os.path.exists(needed):
            raise SystemExit("missing expected file: %s" % needed)
    pm = read("Update/PythonModules.cs")
    for needle in ("SitePackagesDir", "BuildEnvironment(psi, found, moduleDir, dataDir, tmpDir)",
                   "InstallHint", "module selftest"):
        if needle not in pm:
            raise SystemExit("PythonModules.cs is missing: %s" % needle)
    sc = read("Resources/sitecustomize.py")
    if "prctl(1, 9)" not in sc or "ctypes._endian" not in sc:
        raise SystemExit("sitecustomize.py is missing the PDEATHSIG bootstrap")
    hf = read("Registry/HardwareFingerprint.cs")
    if "machine-id" not in hf or "GetProp" not in hf or "ManagementObjectSearcher" in hf:
        raise SystemExit("HardwareFingerprint.cs is not the Linux version")
    pj = read("Update/ProcessJail.cs")
    if "FindPrlimit" not in pj or "RLIMIT_AS" not in pj:
        raise SystemExit("ProcessJail.cs is not the Linux version")
    print("port applied and sanity-checked")


# ---------------------------------------------------------------------------
# Build + smoke tests
# ---------------------------------------------------------------------------

def ensure_dotnet():
    if shutil.which("dotnet"):
        return
    root = os.environ.get("RUNNER_TEMP") or tempfile.mkdtemp(prefix="styleos-dotnet-")
    install_dir = os.path.join(root, "dotnet")
    if not os.path.exists(os.path.join(install_dir, "dotnet")):
        script = os.path.join(root, "dotnet-install.sh")
        with urllib.request.urlopen("https://dot.net/v1/dotnet-install.sh") as response:
            with open(script, "wb") as handle:
                handle.write(response.read())
        os.chmod(script, 0o755)
        sh("bash", script, "--channel", "8.0", "--install-dir", install_dir)
    os.environ["PATH"] = install_dir + os.pathsep + os.environ.get("PATH", "")
    print("dotnet installed at %s" % install_dir)


def build_and_test():
    ensure_dotnet()
    print(":: publishing portable")
    sh("dotnet", "publish", "styleos.csproj", "-c", "Release", "-o", "out/portable",
       "-p:UseAppHost=false", "-nologo")
    print(":: publishing linux-x64")
    sh("dotnet", "publish", "styleos.csproj", "-c", "Release", "-r", "linux-x64",
       "--self-contained", "true", "-o", "out/linux-x64", "-nologo")
    print(":: publishing linux-arm64")
    sh("dotnet", "publish", "styleos.csproj", "-c", "Release", "-r", "linux-arm64",
       "--self-contained", "true", "-o", "out/linux-arm64", "-nologo")
    print(":: smoke tests")
    sh("bash", "tests/smoke.sh", "out/linux-x64/StyleOS")
    print(":: build + smoke tests passed")


def package():
    os.makedirs("dist", exist_ok=True)
    sh("tar", "-czf", "dist/styleos-linux-x64.tar.gz", "-C", "out/linux-x64", ".")
    sh("tar", "-czf", "dist/styleos-linux-arm64.tar.gz", "-C", "out/linux-arm64", ".")
    sh("tar", "-czf", "dist/styleos-portable.tar.gz", "-C", "out/portable", ".")
    sh("bash", "-c", "cd dist && sha256sum *.tar.gz > SHA256SUMS.txt")
    shutil.copy2("whatsnew.txt", os.path.join("dist", "whatsnew.txt"))
    print("dist: " + " ".join(sorted(os.listdir("dist"))))


# ---------------------------------------------------------------------------
# Commit, tag, release
# ---------------------------------------------------------------------------

def token_from_git():
    proc = subprocess.run(["git", "config", "--get-regexp", r"http\..*\.extraheader"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    for line in proc.stdout.splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2 and parts[1].startswith("AUTHORIZATION: basic "):
            encoded = parts[1][len("AUTHORIZATION: basic "):].strip()
            try:
                decoded = base64.b64decode(encoded).decode("utf-8", "replace")
                if ":" in decoded:
                    return decoded.split(":", 1)[1]
            except Exception:
                pass
    return None


def api(method, path, token, payload=None, upload=None, content_type=None):
    url = path if path.startswith("http") else API_BASE + path
    headers = {"Authorization": "Bearer " + token,
               "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    data = None
    if upload is not None:
        headers["Content-Type"] = content_type or "application/octet-stream"
        data = upload
    elif payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request) as response:
            body = response.read()
            return response.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as error:
        body = error.read()
        try:
            parsed = json.loads(body) if body else {}
        except Exception:
            parsed = {"raw": body.decode("utf-8", "replace")}
        return error.code, parsed


def release_complete(token):
    if not token:
        return False
    status, release = api("GET", "/releases/tags/" + TAG, token)
    if status != 200:
        return False
    wanted = {"styleos-linux-x64.tar.gz", "styleos-linux-arm64.tar.gz",
              "styleos-portable.tar.gz", "SHA256SUMS.txt", "whatsnew.txt"}
    have = {asset.get("name") for asset in release.get("assets", [])}
    return wanted.issubset(have)


def commit_push_tag_release():
    git("config", "user.name", "styleos-bot")
    git("config", "user.email", "styleos-bot@users.noreply.github.com")
    git("add", "-A")
    if os.path.exists("port"):
        git("rm", "-r", "-q", "-f", "port", check=False)
    git("commit", "-q", "-m", PORT_COMMIT_MESSAGE)

    git("push", "origin", "HEAD:main")
    print("pushed to main")

    tag_exists = git("ls-remote", "--tags", "origin", "refs/tags/" + TAG, check=False).stdout.strip()
    if not tag_exists:
        git("tag", TAG)
        git("push", "origin", "refs/tags/" + TAG)
        print("tagged %s" % TAG)
    else:
        print("tag %s already exists" % TAG)

    token = token_from_git()
    if not token:
        raise SystemExit("could not read the API token from git config; "
                         "the release has to be created by hand from the dist/ artifacts")

    status, release = api("GET", "/releases/tags/" + TAG, token)
    if status != 200:
        status, release = api("POST", "/releases", token, payload={
            "tag_name": TAG,
            "name": RELEASE_NAME,
            "body": read("whatsnew.txt"),
            "prerelease": False,
        })
        if status not in (200, 201):
            raise SystemExit("could not create the release: %s %s" % (status, release))
        print("release %s created" % RELEASE_NAME)
    else:
        print("release %s already exists" % RELEASE_NAME)

    existing = {asset.get("name") for asset in release.get("assets", [])}
    upload_base = release.get("upload_url", "").split("{")[0]
    if not upload_base:
        raise SystemExit("release has no upload_url: %s" % release)
    for name in ("styleos-linux-x64.tar.gz", "styleos-linux-arm64.tar.gz",
                 "styleos-portable.tar.gz", "SHA256SUMS.txt", "whatsnew.txt"):
        if name in existing:
            continue
        path = os.path.join("dist", name)
        with open(path, "rb") as handle:
            data = handle.read()
        status, result = api("POST", upload_base + "?name=" + name, token,
                             upload=data, content_type="application/octet-stream")
        if status not in (200, 201):
            raise SystemExit("upload of %s failed: %s %s" % (name, status, result))
        print("asset uploaded: %s (%d bytes)" % (name, len(data)))

    print("RELEASE DONE: https://github.com/timdem228/styleos-linux/releases/tag/" + TAG)


# ---------------------------------------------------------------------------

def main():
    print("== styleos-linux 1.1.8 port%s" % (" (local mode)" if LOCAL_MODE else ""))
    ported = ('public const string Version = "1.1.8"' in read("Core/Kernel.cs"))

    token = None if LOCAL_MODE else token_from_git()
    if ported:
        if not LOCAL_MODE and release_complete(token):
            print("port already applied and release complete - nothing to do")
            return
        print("port already applied - continuing to build and release")
    else:
        do_port()

    build_and_test()
    package()

    if LOCAL_MODE:
        print("local mode: not committing, tagging or releasing")
        return
    commit_push_tag_release()


if __name__ == "__main__":
    main()



