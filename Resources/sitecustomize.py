"""Auto-loaded by Python when StyleOS launches a module (StyleOS puts this folder on
PYTHONPATH for that one process only). It is what makes the sandbox apply even to a
module that never imports styleos itself.

This must run before styleos installs its audit hook, because it uses ctypes - which
the sandbox blocks for modules without the 'process' permission. What it does is the
Linux/Termux half of the OS-level limits (see ProcessJail.cs): PR_SET_PDEATHSIG makes
the module's process die with StyleOS, so a killed or crashed StyleOS never leaves an
orphaned module running. Off Windows only; failures are harmless - best effort.

Python normally shrugs off an error in sitecustomize and carries on - which here would
mean silently running WITHOUT the sandbox. So any failure ends the process instead.
"""
import sys

if sys.platform != 'win32':
    try:
        import ctypes
        import os

        _libc = None
        for _name in ('libc.so.6', 'libc.so', 'libc.dylib'):
            try:
                _libc = ctypes.CDLL(_name, use_errno=True)
                break
            except OSError:
                continue
        if _libc is not None and hasattr(_libc, 'prctl'):
            _parent = os.getppid()
            _libc.prctl(1, 9)          # PR_SET_PDEATHSIG, SIGKILL
            if os.getppid() != _parent:
                # StyleOS died between fork and prctl - follow it instead of lingering.
                os._exit(97)

        # The prctl syscall has already happened (kernel state, not Python state), so the
        # modules this used can go again: a module must not find ctypes in sys.modules,
        # already imported - 'import ctypes' has to hit the sandbox's import blocker.
        del _libc
        for _name in ('ctypes.util', 'ctypes._endian', 'ctypes', '_ctypes'):
            sys.modules.pop(_name, None)
        del ctypes
    except Exception:
        pass                            # best effort; the audit hook below still applies

try:
    import styleos
    if not styleos._sandbox_ready():
        raise RuntimeError('the audit hook is not installed')
except BaseException as _error:
    try:
        sys.stderr.write('StyleOS: the module sandbox failed to start (%r) - refusing to run.\n'
                         % (_error,))
        sys.stderr.flush()
    finally:
        import os
        os._exit(97)
