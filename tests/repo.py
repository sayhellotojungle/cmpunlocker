import os
import pathlib
import re
import shutil
import subprocess
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", ".build", "__pycache__"}


def _files(suffix):
    return sorted(p for p in ROOT.rglob("*" + suffix)
                  if not SKIP_DIRS & set(p.relative_to(ROOT).parts))


def sh_files():
    return _files(".sh")


def py_files():
    return _files(".py")


def rel(path):
    return str(path.relative_to(ROOT))


BASH_CANDIDATES = (
    os.environ.get("CMPUNLOCKER_BASH"),
    "bash",
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
    "/bin/bash",
    "/usr/bin/bash",
)

_BASH = None


def bash():
    """A bash that actually runs a script file, or None when the machine has no such thing.

    Asking for "bash" by name is not enough on Windows: the PATH can hold the WSL stub,
    which answers ``bash -c`` from the launcher without ever starting a Linux process and
    then fails with a Windows service error (0x8007072c) and a UTF-16 message the moment
    it is handed a file -- so a suite that trusted PATH turns every bash-driven guard
    into a failure on a machine that merely has no Linux userland.  Hence the probe
    below: a script written to a temp dir and named as Windows names it, which only a
    real bash executes.  A suite whose answer is None skips rather than asserts, because
    these tests are about the script and not about the host that runs it.
    """
    global _BASH
    if _BASH is None:
        _BASH = ""
        handle, script = tempfile.mkstemp(suffix=".sh")
        with os.fdopen(handle, "wb") as stream:
            stream.write(b"printf ok\n")
        for candidate in BASH_CANDIDATES:
            if not candidate:
                continue
            try:
                done = subprocess.run([candidate, script], stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if done.returncode == 0 and done.stdout == b"ok":
                _BASH = candidate
                break
        os.unlink(script)
    return _BASH or None


def require(*tools):
    """Skip the calling test unless every tool it shells out to is installed.

    A guard that cannot start because its tool is absent has nothing to say about the
    code, and a checkout that fails one test per guard reports the checkout rather than
    the change under test.  The gate is the Linux box, where every one of these is
    installed, and a run there that reports no skips is the run that counts; the message
    names what is missing, so a skipped run still reads as an inventory of what was
    actually checked.
    """
    missing = [name for name in tools if shutil.which(name) is None]
    if missing:
        pytest.skip("not installed here: " + ", ".join(missing))


def require_bash(*tools):
    """Skip unless a real bash, POSIX paths and these tools are all present.

    The guards drive bash, tar and patch over paths written for a Unix host, so on a
    checkout whose paths are not that kind every assertion inside one of them is a
    verdict about the host.  bash() explains why the name on PATH cannot answer that.
    """
    if os.name != "posix":
        pytest.skip("this host does not hand its children POSIX paths, so a guard run "
                    "here would be a verdict about the checkout rather than the script")
    if bash() is None:
        pytest.skip("no bash that runs a script here: there is no guard to run")
    require(*tools)


def versions():
    lines = (ROOT / "driver" / "VERSION").read_text(encoding="utf-8").splitlines()
    return [v for v in lines if re.fullmatch(r"\d+\.\d+\.\d+", v)]


def patch_order():
    text = (ROOT / "driver" / "build.sh").read_text(encoding="utf-8")
    m = re.search(r"PATCH_ORDER=\(\n(.*?)\n\)", text, re.S)
    assert m, "PATCH_ORDER not found in driver/build.sh"
    return m.group(1).split()


def dynfb():
    """driver/dynfb/apply.py as a module: the hook table, not a copy of it."""
    import importlib.util

    path = ROOT / "driver" / "dynfb" / "apply.py"
    spec = importlib.util.spec_from_file_location("dynfb_apply", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def keeper():
    """tools/hbm-lease.py as a module.

    Importing it, rather than reading it as text, is what lets the bus-id decoding
    be tested against the byte layout NVML's own struct declares: a struct field
    that goes missing is a card named from somebody else's bytes, and no
    amount of matching strings in the source can see that happen.  Nothing here
    touches libnvidia-ml: the library is opened in Nvml.__init__, and the tests
    below only build NvmlPciInfo values and call methods that read them.
    """
    import importlib.util

    path = ROOT / "tools" / "hbm-lease.py"
    spec = importlib.util.spec_from_file_location("hbm_lease", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bash_array(name):
    """A bash array literal in driver/build.sh, either written form."""
    text = (ROOT / "driver" / "build.sh").read_text(encoding="utf-8")
    m = re.search(r"^" + re.escape(name) + r"=\(\n(.*?)\n\)", text, re.S | re.M)
    if m:
        return [line.strip() for line in m.group(1).splitlines() if line.strip()]
    m = re.search(r"^" + re.escape(name) + r"=\(([^)\n]*)\)", text, re.M)
    assert m, "%s not found in driver/build.sh" % name
    return m.group(1).split()


def p2p_patch_order(mode=None):
    """The optional P2P patches: one path's list, or both when mode is None.

    The two paths are kept apart because build.sh does: RM carries one PCIe P2P
    protocol per peer pair, so no build ever applies both lists.
    """
    if mode is None:
        return (_bash_array("P2P_BAR1_PATCH_ORDER")
                + _bash_array("P2P_MAILBOX_PATCH_ORDER"))
    return _bash_array("P2P_%s_PATCH_ORDER" % mode.upper())
